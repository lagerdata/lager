# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The /console routes on :9000, and the box-side Python client
(``UARTNet.console``) talking to them over real HTTP on localhost."""

import threading
import time

import pytest
from flask import Flask
from werkzeug.serving import make_server

from lager.console import capture as capture_mod
from lager.console import registry
from lager.http_handlers.console import register_console_routes
from lager.protocols.uart import console_client
from lager.protocols.uart.console_client import (
    Console, ConsoleError, ConsoleTimeout, ConsoleWriteInUse,
)

from .test_console_capture import FakePort, wait_for


@pytest.fixture
def ports(monkeypatch):
    ports = {'uart1': FakePort('/dev/ttyUSB0')}

    def factory(name):
        if name not in ports:
            raise registry.UnknownConsole(f"Net '{name}' not found")
        return ports[name]

    monkeypatch.setattr(registry, 'source_factory', factory)
    monkeypatch.setattr(capture_mod, 'PID_CHECK_S', 0.05)
    monkeypatch.setattr(capture_mod, 'OPEN_RETRY_S', 0.05)
    registry._captures.clear()
    yield ports
    registry.stop_all()


@pytest.fixture
def client(ports):
    app = Flask(__name__)
    register_console_routes(app)
    return app.test_client()


@pytest.fixture
def server(ports):
    app = Flask(__name__)
    register_console_routes(app)
    srv = make_server('127.0.0.1', 0, app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f'http://127.0.0.1:{srv.server_port}'
    srv.shutdown()


def _running(name='uart1'):
    cap = registry.get(name)
    return cap is not None and cap.state == capture_mod.RUNNING


class TestRoutes:
    def test_first_read_starts_the_capture(self, client, ports):
        r = client.get('/console/uart1')
        assert r.status_code == 200
        assert r.get_json()['lines'] == [] and r.get_json()['net'] == 'uart1'
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'boot\nready\n')
        assert wait_for(lambda: registry.get('uart1').buffer.next_seq == 2)
        body = client.get('/console/uart1?since=0').get_json()
        assert [line['text'] for line in body['lines']] == ['boot', 'ready']
        assert body['next_cursor'] == 2 and body['state'] == 'running'

    def test_an_unknown_net_is_404_not_found(self, client):
        r = client.get('/console/nope')
        assert r.status_code == 404 and r.get_json()['code'] == 'not_found'

    def test_until_returns_on_the_match(self, client, ports):
        client.get('/console/uart1')
        assert wait_for(_running)

        def later():
            time.sleep(0.1)
            ports['uart1'].incoming.put(b'still booting\nREADY v2\n')
        threading.Thread(target=later).start()
        start = time.monotonic()
        body = client.get('/console/uart1?since=now&until=READY%20v(%5Cd)&wait=5').get_json()
        assert body['reason'] == 'matched' and body['match']['text'] == 'READY v2'
        assert time.monotonic() - start < 3

    @pytest.mark.parametrize('query', ['since=abc', 'since=-1x', 'wait=999', 'until=(',
                                       'max_lines=0', 'since=-xs'])
    def test_bad_arguments_are_400(self, client, query):
        r = client.get(f'/console/uart1?{query}')
        assert r.status_code == 400 and r.get_json()['code'] == 'bad_request'

    def test_since_age(self, client, ports):
        client.get('/console/uart1')
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'x\n')
        assert wait_for(lambda: registry.get('uart1').buffer.next_seq == 1)
        assert len(client.get('/console/uart1?since=-30s').get_json()['lines']) == 1

    def test_write_and_the_write_lease(self, client, ports):
        r = client.post('/console/uart1/write',
                        json={'holder': 'a', 'text': 'version', 'newline': True})
        assert r.status_code == 200 and r.get_json()['written'] == 9
        assert ports['uart1'].written == [b'version\r\n']
        r = client.post('/console/uart1/write', json={'holder': 'b', 'data_hex': '00'})
        assert r.status_code == 409
        assert r.get_json()['code'] == 'write_in_use' and r.get_json()['held_by'] == 'a'
        r = client.post('/console/uart1/write', json={'holder': 'a', 'release': True})
        assert r.get_json()['released'] is True

    def test_write_while_paused_is_409_not_running(self, client):
        client.get('/console/uart1')
        assert wait_for(_running)
        client.post('/console/uart1/pause', json={'lease': 'L1'})
        r = client.post('/console/uart1/write', json={'holder': 'a', 'text': 'x'})
        assert r.status_code == 409 and r.get_json()['code'] == 'not_running'

    def test_pause_and_resume(self, client, ports):
        client.get('/console/uart1')
        assert wait_for(_running)
        r = client.post('/console/uart1/pause', json={'lease': 'L1', 'reason': 'test'})
        assert r.get_json()['paused'] == ['uart1'] and not ports['uart1'].is_open
        r = client.post('/console/uart1/resume', json={'lease': 'L1'})
        assert r.get_json()['resumed'] == ['uart1']
        assert wait_for(_running)

    def test_pause_with_nothing_running_does_not_start_a_capture(self, client):
        r = client.post('/console/uart1/pause', json={'lease': 'L1'})
        assert r.status_code == 200 and r.get_json()['paused'] == []
        assert registry.get('uart1') is None

    def test_list_and_stop(self, client):
        client.get('/console/uart1')
        assert wait_for(_running)
        consoles = client.get('/console').get_json()['consoles']
        assert [c['net'] for c in consoles] == ['uart1']
        assert consoles[0]['source']['device_path'] == '/dev/ttyUSB0'
        assert client.delete('/console/uart1').get_json()['stopped'] is True
        assert client.delete('/console/uart1').status_code == 404



SECRET = '/srv/private/token-1234'


class TestRepliesCarryNoExceptionText:
    """Error replies are built from the net name, the parameter, the state and
    the lease holder; an exception's own text only reaches the box log."""

    def _assert_clean(self, r):
        assert SECRET not in r.get_data(as_text=True)

    def test_unknown_net(self, client, monkeypatch):
        def factory(name):
            raise registry.UnknownConsole(f'lookup failed in {SECRET}')
        monkeypatch.setattr(registry, 'source_factory', factory)
        r = client.get('/console/nope')
        assert r.status_code == 404 and r.get_json()['code'] == 'not_found'
        assert r.get_json()['error'] == "'nope' is not a saved uart net on this box"
        self._assert_clean(r)

    def test_missing_device(self, client, monkeypatch):
        def factory(name):
            raise FileNotFoundError(2, 'No such file', SECRET)
        monkeypatch.setattr(registry, 'source_factory', factory)
        r = client.get('/console/uart1')
        assert r.status_code == 503 and r.get_json()['code'] == 'device_missing'
        assert r.get_json()['net'] == 'uart1'
        self._assert_clean(r)

    @pytest.mark.parametrize('query', ['since=SECRETVALUE', 'since=-SECRETs',
                                       'wait=SECRET', 'max_lines=SECRET',
                                       'until=(SECRET'])
    def test_bad_arguments_do_not_echo_the_value_or_the_parser_error(self, client, query):
        r = client.get(f'/console/uart1?{query}')
        assert r.status_code == 400 and r.get_json()['code'] == 'bad_request'
        text = r.get_data(as_text=True).lower()
        assert 'secret' not in text and 'position' not in text

    def test_bad_hex(self, client):
        r = client.post('/console/uart1/write', json={'holder': 'a', 'data_hex': 'zz'})
        assert r.status_code == 400 and r.get_json()['code'] == 'bad_request'
        assert 'position' not in r.get_json()['error']

    def test_write_in_use_names_the_holder(self, client):
        client.post('/console/uart1/write', json={'holder': 'agent-a', 'text': 'x'})
        r = client.post('/console/uart1/write', json={'holder': 'agent-b', 'text': 'y'})
        body = r.get_json()
        assert r.status_code == 409 and body['code'] == 'write_in_use'
        assert body['held_by'] == 'agent-a'
        assert body['error'] == "another client is writing to console 'uart1': agent-a"

    def test_not_running_names_the_state(self, client):
        client.get('/console/uart1')
        assert wait_for(_running)
        client.post('/console/uart1/pause', json={'lease': 'L1'})
        body = client.post('/console/uart1/write', json={'holder': 'a', 'text': 'x'}).get_json()
        assert body['code'] == 'not_running' and body['state'] == 'paused'
        assert body['error'] == "console 'uart1' is paused; it cannot be written now"

    def test_a_device_write_error_is_logged_not_returned(self, client, ports, caplog):
        def boom(data):
            raise OSError(5, f'I/O error on {SECRET}')
        ports['uart1'].write = boom
        with caplog.at_level('ERROR'):
            r = client.post('/console/uart1/write', json={'holder': 'a', 'text': 'x'})
        assert r.status_code == 500 and r.get_json()['code'] == 'write_failed'
        assert r.get_json()['error'] == "write to console 'uart1' failed; see the box log"
        self._assert_clean(r)
        assert SECRET in caplog.text


class TestPythonClient:
    def test_expect_sees_only_lines_after_the_console_was_opened(self, server, ports):
        ports['uart1'].incoming.put(b'READY old\n')
        Console('uart1', base_url=server)          # starts the capture
        assert wait_for(_running)
        assert wait_for(lambda: registry.get('uart1').buffer.next_seq >= 1)
        con = Console('uart1', base_url=server)
        threading.Timer(0.1, lambda: ports['uart1'].incoming.put(
            b'noise\nREADY new 42\n')).start()
        m = con.expect(r'READY new (\d+)', timeout=5)
        assert m.group(1) == '42' and [l.text for l in m.lines] == ['noise', 'READY new 42']

    def test_expect_twice_does_not_rematch(self, server, ports):
        con = Console('uart1', base_url=server)
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'ok 1\nok 2\n')
        assert con.expect(r'ok \d', timeout=3).line.text == 'ok 1'
        assert con.expect(r'ok \d', timeout=3).line.text == 'ok 2'

    def test_expect_timeout_raises_a_timeout_error_with_the_lines(self, server, ports):
        con = Console('uart1', base_url=server)
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'still booting\n')
        with pytest.raises(TimeoutError) as exc:
            con.expect('NEVER', timeout=0.5)
        assert isinstance(exc.value, ConsoleTimeout)
        assert [l.text for l in exc.value.lines] == ['still booting']

    def test_case_insensitive_pattern_matches_on_the_box(self, server, ports):
        import re
        con = Console('uart1', base_url=server)
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'BOOTED\n')
        assert con.expect(re.compile('booted', re.I), timeout=3).line.text == 'BOOTED'

    def test_lines_since_age_and_cursor(self, server, ports):
        con = Console('uart1', base_url=server)
        assert wait_for(_running)
        ports['uart1'].incoming.put(b'a\nb\n')
        assert wait_for(lambda: registry.get('uart1').buffer.next_seq == 2)
        assert [l.text for l in con.lines()] == ['a', 'b']
        assert [l.text for l in con.lines(since=1)] == ['b']
        assert [l.text for l in con.lines(since=-30)] == ['a', 'b']

    def test_send_and_the_write_lease(self, server, ports):
        a = Console('uart1', base_url=server, holder='a')
        b = Console('uart1', base_url=server, holder='b')
        assert wait_for(_running)
        assert a.send('help') == 6
        with pytest.raises(ConsoleWriteInUse) as exc:
            b.write(b'\x03')
        assert exc.value.held_by == 'a'
        a.release()
        b.write(b'\x03')
        assert ports['uart1'].written == [b'help\r\n', b'\x03']

    def test_an_unknown_net_raises(self, server):
        with pytest.raises(ConsoleError) as exc:
            Console('nope', base_url=server)
        assert exc.value.status == 404

    def test_pause_capture_is_a_no_op_without_a_box(self):
        assert console_client.pause_capture('uart1', base_url='http://127.0.0.1:9') is None

    def test_pause_capture_round_trip(self, server, ports):
        Console('uart1', base_url=server)
        assert wait_for(_running)
        lease = console_client.pause_capture('uart1', base_url=server)
        assert lease and not ports['uart1'].is_open
        console_client.resume_capture('uart1', lease, base_url=server)
        assert wait_for(_running)
