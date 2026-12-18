# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Per-net safe state: the table, the restore, the routes and the job-end hook.

The end-to-end path -- a real job driving a simulated supply, ended each way,
with the box restoring it -- is in test_safe_state_teardown.py. This file pins
the pieces: what may be declared, the order and isolation of a restore, the
:9000 routes, and the hook the executor hands to the stream functions.
"""

import json
import subprocess
import sys
import threading
import time

import pytest
from flask import Flask

from lager import safe_state
from lager.exec import process, quiesce
from lager.http_handlers import safe_state_handler
from lager.python import executor


# --------------------------------------------------------------------------- #
# What may be declared                                                        #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize('role,value', [
    (role, value) for role, values in safe_state.ALLOWED.items() for value in values
])
def test_every_listed_value_is_accepted_for_its_role(role, value):
    assert safe_state.validate(role, value) == (value, None)


def test_values_are_normalized():
    assert safe_state.validate('power-supply', ' OFF ') == ('off', None)


@pytest.mark.parametrize('role,value', [
    ('power-supply', 'low'),
    ('gpio', 'off'),
    ('dac', 'off'),
    ('battery', 'zero'),
    ('eload', 'high'),
])
def test_a_value_for_another_role_is_refused(role, value):
    normalized, error = safe_state.validate(role, value)
    assert normalized is None and error and role in error


def test_usb_ports_can_never_have_one():
    normalized, error = safe_state.validate('usb', 'off')
    assert normalized is None
    assert 'USB' in error


@pytest.mark.parametrize('role', ['uart', 'debug', 'scope', 'i2c', 'adc', '', None])
def test_roles_without_a_safe_state_are_refused_by_name(role):
    _, error = safe_state.validate(role, 'off')
    assert error and 'power-supply' in error  # names the roles that can


def test_none_clears():
    assert safe_state.validate('power-supply', None) == (None, None)


def test_a_non_string_is_refused():
    _, error = safe_state.validate('gpio', 1)
    assert error


# --------------------------------------------------------------------------- #
# The plan                                                                    #
# --------------------------------------------------------------------------- #

def _net(name, role, state=None, **extra):
    rec = {'name': name, 'role': role, **extra}
    if state is not None:
        rec['safe_state'] = state
    return rec


def test_nets_without_a_safe_state_are_not_in_the_plan():
    assert safe_state.plan([_net('A', 'power-supply'), _net('B', 'gpio')]) == []


def test_power_is_restored_before_signals():
    plan = safe_state.plan([
        _net('RESET', 'gpio', 'low'),
        _net('VREF', 'dac', 'zero'),
        _net('LOAD', 'eload', 'off'),
        _net('VBAT', 'battery', 'off'),
        _net('VDD', 'power-supply', 'off'),
    ])
    assert [s['role'] for s in plan] == ['power-supply', 'battery', 'eload', 'dac', 'gpio']


def test_an_invalid_stored_value_is_skipped_not_guessed():
    # A file edited by hand, or a net whose role changed after the value was set.
    plan = safe_state.plan([_net('P', 'usb', 'off'), _net('Q', 'gpio', 'off'),
                            _net('VDD', 'power-supply', 'off')])
    assert [s['name'] for s in plan] == ['VDD']


def test_other_fields_on_the_record_are_ignored():
    plan = safe_state.plan([_net('VDD', 'power-supply', 'off', protected=True,
                                 safety_limits={'max_voltage': 5})])
    assert plan == [{'name': 'VDD', 'role': 'power-supply', 'target': 'off'}]


def test_any_declared_reads_the_saved_nets_file(tmp_path, monkeypatch):
    path = tmp_path / 'saved_nets.json'
    monkeypatch.setattr(safe_state, 'SAVED_NETS_PATH', str(path))
    assert safe_state.any_declared() is False  # no file
    path.write_text(json.dumps([_net('VDD', 'power-supply')]))
    assert safe_state.any_declared() is False
    path.write_text(json.dumps([_net('VDD', 'power-supply', 'off')]))
    assert safe_state.any_declared() is True
    path.write_text('{not json')
    assert safe_state.any_declared() is False


# --------------------------------------------------------------------------- #
# The restore                                                                 #
# --------------------------------------------------------------------------- #

class Recorder:
    def __init__(self):
        self.calls = []

    def ok(self, name):
        self.calls.append(name)

    def fail(self, name):
        self.calls.append(name)
        raise RuntimeError('instrument did not answer')

    def hang(self, name):
        self.calls.append(name)
        time.sleep(5)


def test_every_declared_net_is_restored_in_order():
    rec = Recorder()
    report = safe_state.apply(
        [_net('RESET', 'gpio', 'low'), _net('VDD', 'power-supply', 'off')],
        reason='cli', executors={('power-supply', 'off'): rec.ok, ('gpio', 'low'): rec.ok})
    assert rec.calls == ['VDD', 'RESET']
    assert report['ok'] is True
    assert [n['ok'] for n in report['nets']] == [True, True]
    assert report['reason'] == 'cli'


def test_one_failure_does_not_stop_the_others():
    rec = Recorder()
    report = safe_state.apply(
        [_net('VDD', 'power-supply', 'off'), _net('RESET', 'gpio', 'low')],
        reason='job-end', job='j1',
        executors={('power-supply', 'off'): rec.fail, ('gpio', 'low'): rec.ok})
    assert rec.calls == ['VDD', 'RESET']
    assert report['ok'] is False
    vdd, reset = report['nets']
    assert vdd['ok'] is False and 'did not answer' in vdd['error']
    assert reset['ok'] is True and reset['error'] is None
    lines = safe_state.failure_lines(report)
    assert len(lines) == 1 and 'VDD' in lines[0]


def test_a_net_that_hangs_is_cut_off_and_the_rest_still_run():
    rec = Recorder()
    started = time.monotonic()
    report = safe_state.apply(
        [_net('VDD', 'power-supply', 'off'), _net('RESET', 'gpio', 'low')],
        reason='cli', per_net_timeout_s=0.2,
        executors={('power-supply', 'off'): rec.hang, ('gpio', 'low'): rec.ok})
    assert time.monotonic() - started < 2
    assert 'did not finish' in report['nets'][0]['error']
    assert report['nets'][1]['ok'] is True


def test_the_total_budget_is_enforced():
    rec = Recorder()
    report = safe_state.apply(
        [_net('A', 'power-supply', 'off'), _net('B', 'power-supply', 'off')],
        reason='cli', per_net_timeout_s=0.3, budget_s=0.2,
        executors={('power-supply', 'off'): rec.hang})
    assert rec.calls == ['A']
    assert 'not attempted' in report['nets'][1]['error']
    assert report['ok'] is False


def test_nothing_declared_is_vacuously_ok():
    report = safe_state.apply([_net('A', 'uart')], reason='cli', executors={})
    assert report['ok'] is True and report['nets'] == []


def test_every_allowed_pair_has_a_default_executor():
    pairs = {(role, value) for role, values in safe_state.ALLOWED.items() for value in values}
    assert pairs == set(safe_state.DEFAULT_EXECUTORS)


def test_the_supply_executor_goes_through_the_routes_proxy(monkeypatch):
    from lager.http_handlers import supply

    class Proxy:
        disabled = False

        def disable(self):
            Proxy.disabled = True

    monkeypatch.setattr(supply, '_resolve_supply_proxy', lambda name: (Proxy(), 1, {}))
    safe_state.DEFAULT_EXECUTORS[('power-supply', 'off')]('VDD')
    assert Proxy.disabled


def test_the_battery_executor_goes_through_the_routes_proxy(monkeypatch):
    from lager.http_handlers import battery

    class Proxy:
        disabled = False

        def disable(self):
            Proxy.disabled = True

    monkeypatch.setattr(battery, '_resolve_battery_proxy', lambda name: (Proxy(), 1))
    safe_state.DEFAULT_EXECUTORS[('battery', 'off')]('VBAT')
    assert Proxy.disabled


@pytest.mark.parametrize('role,value,action,params', [
    ('eload', 'off', 'disable', {}),
    ('solar', 'off', 'stop', {}),
    ('dac', 'zero', 'set', {'value': 0}),
    ('gpio', 'low', 'output_low', {}),
    ('gpio', 'high', 'output_high', {}),
])
def test_net_command_roles_use_the_net_command_handlers(monkeypatch, role, value, action, params):
    from lager.http_handlers import net_command
    seen = []
    monkeypatch.setitem(net_command.ROLE_ACTIONS, role,
                        lambda name, r, a, p: seen.append((name, r, a, p)))
    safe_state.DEFAULT_EXECUTORS[(role, value)]('N')
    assert seen == [('N', role, action, params)]


# --------------------------------------------------------------------------- #
# The :9000 routes                                                            #
# --------------------------------------------------------------------------- #

@pytest.fixture
def routes(monkeypatch):
    store = {'nets': [
        _net('VDD', 'power-supply', instrument='Siglent_SPD1168X', protected=True),
        _net('PORT1', 'usb'),
        _net('K', 'power-supply'),
        _net('K', 'battery'),
        _net('RESET', 'gpio', 'low'),
    ]}
    from lager.nets.net import Net
    monkeypatch.setattr(Net, 'get_local_nets', classmethod(lambda cls: store['nets']))

    def save(cls, nets):
        store['nets'] = [dict(n) for n in nets]
    monkeypatch.setattr(Net, 'save_local_nets', classmethod(save))
    app = Flask(__name__)
    safe_state_handler.register_safe_state_routes(app)
    return app.test_client(), store


def _by(store, name, role):
    return next(n for n in store['nets'] if n['name'] == name and n['role'] == role)


def test_put_sets_the_value_and_leaves_every_other_field_alone(routes):
    client, store = routes
    resp = client.put('/nets/VDD/safe-state', json={'safe_state': 'OFF'})
    assert resp.status_code == 200
    assert resp.get_json()['safe_state'] == 'off'
    vdd = _by(store, 'VDD', 'power-supply')
    assert vdd == {'name': 'VDD', 'role': 'power-supply', 'instrument': 'Siglent_SPD1168X',
                   'protected': True, 'safe_state': 'off'}


def test_put_null_clears(routes):
    client, store = routes
    resp = client.put('/nets/RESET/safe-state', json={'safe_state': None})
    assert resp.status_code == 200
    assert 'safe_state' not in _by(store, 'RESET', 'gpio')


def test_put_refuses_a_usb_port(routes):
    client, store = routes
    resp = client.put('/nets/PORT1/safe-state', json={'safe_state': 'off'})
    assert resp.status_code == 400
    assert 'USB' in resp.get_json()['error']
    assert 'safe_state' not in _by(store, 'PORT1', 'usb')


def test_put_refuses_a_value_the_role_cannot_take(routes):
    client, _ = routes
    resp = client.put('/nets/RESET/safe-state', json={'safe_state': 'off'})
    assert resp.status_code == 400


def test_put_to_an_unknown_net_is_404(routes):
    client, _ = routes
    assert client.put('/nets/NOPE/safe-state', json={'safe_state': 'off'}).status_code == 404


def test_put_needs_the_key(routes):
    client, _ = routes
    assert client.put('/nets/VDD/safe-state', json={'state': 'off'}).status_code == 400
    assert client.put('/nets/VDD/safe-state', data='nope').status_code == 400


def test_a_shared_name_updates_every_record_that_accepts_it(routes):
    client, store = routes
    assert client.put('/nets/K/safe-state', json={'safe_state': 'off'}).status_code == 200
    assert _by(store, 'K', 'power-supply')['safe_state'] == 'off'
    assert _by(store, 'K', 'battery')['safe_state'] == 'off'


def test_role_narrows_a_shared_name(routes):
    client, store = routes
    resp = client.put('/nets/K/safe-state', json={'safe_state': 'off', 'role': 'battery'})
    assert resp.status_code == 200 and resp.get_json()['records'] == 1
    assert 'safe_state' not in _by(store, 'K', 'power-supply')
    assert _by(store, 'K', 'battery')['safe_state'] == 'off'


def test_get_bench_safe_is_the_plan_and_changes_nothing(routes, monkeypatch):
    client, _ = routes
    monkeypatch.setattr(safe_state, 'DEFAULT_EXECUTORS', {})  # any call would fail
    resp = client.get('/bench/safe')
    assert resp.get_json() == {'nets': [{'name': 'RESET', 'role': 'gpio', 'target': 'low'}]}


def test_post_bench_safe_applies_and_reports(routes, monkeypatch):
    client, _ = routes
    seen = []
    monkeypatch.setattr(safe_state, 'DEFAULT_EXECUTORS', {('gpio', 'low'): seen.append})
    resp = client.post('/bench/safe', json={'reason': 'cli'})
    assert resp.status_code == 200
    body = resp.get_json()
    assert seen == ['RESET']
    assert body['ok'] is True and body['reason'] == 'cli'


def test_post_bench_safe_with_nets_restores_only_those(routes, monkeypatch):
    # lager.testing's per-test teardown names the one net the test used.
    client, store = routes
    store['nets'].append(_net('EN', 'gpio', 'high'))
    seen = []
    monkeypatch.setattr(safe_state, 'DEFAULT_EXECUTORS',
                        {('gpio', 'low'): seen.append, ('gpio', 'high'): seen.append})
    body = client.post('/bench/safe', json={'reason': 'test-teardown', 'nets': ['EN']}).get_json()
    assert seen == ['EN'] and body['ok'] is True and body['reason'] == 'test-teardown'
    body = client.post('/bench/safe', json={'nets': ['nope']}).get_json()
    assert seen == ['EN'] and body['nets'] == [] and body['ok'] is True


def test_a_failed_restore_is_still_200_with_ok_false(routes, monkeypatch):
    client, _ = routes

    def boom(name):
        raise OSError('gone')
    monkeypatch.setattr(safe_state, 'DEFAULT_EXECUTORS', {('gpio', 'low'): boom})
    resp = client.post('/bench/safe')
    assert resp.status_code == 200
    assert resp.get_json()['ok'] is False


# --------------------------------------------------------------------------- #
# The executor's job-end hook                                                 #
# --------------------------------------------------------------------------- #

DECLARED = [_net('VDD', 'power-supply', 'off')]


class FakeRecorder:
    finalized = False

    def __init__(self):
        self.reports = []

    def set_safe_state(self, report):
        self.reports.append(report)


def test_no_hook_when_nothing_is_declared():
    assert executor.make_safe_state_hook('j', nets=[_net('VDD', 'power-supply')]) is None


def test_the_hook_restores_records_and_ends_the_quiesce_entry(monkeypatch):
    calls = []

    def restore(job):
        calls.append(job)
        return {'ok': False, 'nets': [{'name': 'VDD', 'role': 'power-supply',
                                       'target': 'off', 'ok': False, 'error': 'x'}],
                'error': None}
    monkeypatch.setattr(executor, 'restore_safe_state', restore)
    monkeypatch.setattr(executor, '_other_live_jobs', lambda job: [])
    rec = FakeRecorder()
    hook = executor.make_safe_state_hook('j1', rec, nets=DECLARED)
    quiesce.begin_pending_restore('j1', [])
    lines = hook()
    assert calls == ['j1']
    assert rec.reports[0]['ok'] is False
    assert lines and 'VDD' in lines[0]
    assert quiesce.reaping() == []


def test_the_hook_defers_while_another_job_runs(monkeypatch):
    monkeypatch.setattr(executor, 'restore_safe_state',
                        lambda job: pytest.fail('restored under a running job'))
    monkeypatch.setattr(executor, '_other_live_jobs', lambda job: [4242])
    rec = FakeRecorder()
    hook = executor.make_safe_state_hook('j2', rec, nets=DECLARED)
    assert hook() == []
    report = rec.reports[0]
    assert report['ok'] is True and report['skipped'].startswith('deferred')
    assert '4242' in report['skipped']


def test_the_hook_ends_its_quiesce_entry_even_when_the_restore_raises(monkeypatch):
    def restore(job):
        raise RuntimeError('boom')
    monkeypatch.setattr(executor, 'restore_safe_state', restore)
    monkeypatch.setattr(executor, '_other_live_jobs', lambda job: [])
    hook = executor.make_safe_state_hook('j3', nets=DECLARED)
    quiesce.begin_pending_restore('j3', [])
    with pytest.raises(RuntimeError):
        hook()
    assert quiesce.reaping() == []


def test_an_unreachable_net_service_is_a_failed_restore_not_a_crash(monkeypatch):
    monkeypatch.setattr(executor, 'NET_SERVICE_PORT', 1)  # nothing listens there
    report = executor._request_safe_state_restore('j4')
    assert report['ok'] is False
    assert 'could not reach' in report['error']
    assert safe_state.failure_lines(report)


# --------------------------------------------------------------------------- #
# The stream functions run the hook after the child and before the record    #
# --------------------------------------------------------------------------- #

def _spawn(code):
    return subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, bufsize=0)


class OrderRecorder:
    def __init__(self, events):
        self.events = events
        self.finalized = False

    def log_frame(self, fileno, chunk):
        if fileno == 2:
            self.events.append(('frame2', chunk))

    def finalize(self, returncode, ended='exited'):
        self.finalized = True
        self.events.append(('finalize', ended))


def test_attached_hook_runs_after_exit_and_before_finalize_and_exit_frame(tmp_path):
    events = []
    proc = _spawn('print("hi")')

    def hook():
        events.append(('hook', proc.poll()))
        return ['lager python: safe state not restored on VDD']

    frames = list(process.stream_process_output(
        proc, None, set(), recorder=OrderRecorder(events), on_job_end=hook))
    wire = b''.join(frames)
    assert events[0] == ('hook', 0)  # the child had already exited
    assert events[1][0] == 'frame2'
    assert events[2] == ('finalize', 'exited')
    assert wire.index(b'safe state not restored') < wire.rindex(b'- 1 0')


def test_attached_hook_keeps_the_stream_alive_while_it_works(monkeypatch):
    monkeypatch.setattr(process, 'KEEPALIVE_TIME', 0.05)
    proc = _spawn('pass')
    release = threading.Event()

    def hook():
        # Hold the hook until the stream has shown it stays alive. A fixed
        # sleep is flaky on a loaded machine: one scheduler stall eats the
        # whole window and leaves room for a single keepalive.
        release.wait(10)
        return []

    keepalives = 0
    deadline = time.monotonic() + 10
    frames = []
    for frame in process.stream_process_output(proc, None, set(), on_job_end=hook):
        frames.append(frame)
        if frame == b'0 0 ':
            keepalives += 1
            if keepalives >= 2:
                release.set()
        if time.monotonic() > deadline:
            release.set()
    assert keepalives >= 2, frames


def test_attached_hook_runs_once_when_the_client_goes_away():
    events = []
    proc = _spawn('import time\nprint("up", flush=True)\ntime.sleep(30)')

    def hook():
        events.append(proc.poll())
        return []

    gen = process.stream_process_output(proc, None, set(), on_job_end=hook)
    for frame in gen:
        if frame.startswith(b'1 '):
            break
    gen.close()  # the client went away mid-run
    assert len(events) == 1
    assert events[0] is not None, 'the restore ran while the job was still alive'


def test_detached_hook_lines_land_before_the_exit_marker(tmp_path):
    log_path = tmp_path / 'output.log'
    meta_path = tmp_path / 'meta.json'
    meta_path.write_text(json.dumps({'status': 'running'}))
    log_path.write_bytes(b'')
    channel = open(tmp_path / 'chan', 'w+b')
    proc = _spawn('print("hi")')
    events = []

    def hook():
        events.append(proc.poll())
        return ['restore failed']

    process.stream_process_output_to_file(
        proc, channel, set(), str(log_path), str(meta_path), on_job_end=hook)
    log = log_path.read_bytes()
    assert events == [0]
    assert log.index(b'restore failed') < log.rindex(b'- 1 0')


def test_no_hook_means_no_change():
    proc = _spawn('print("hi")')
    frames = list(process.stream_process_output(proc, None, set()))
    assert frames[-1] == b'- 1 0'


# --------------------------------------------------------------------------- #
# Quiesce: an ended job holds the bench until its restore is over             #
# --------------------------------------------------------------------------- #

@pytest.fixture
def clean_quiesce():
    yield
    with quiesce._lock:
        quiesce._pending_restores.clear()
        quiesce._reaping.clear()


def test_a_running_job_does_not_block(clean_quiesce):
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        quiesce.begin_pending_restore('run', [proc.pid])
        assert quiesce.reaping() == []
    finally:
        proc.kill()
        proc.wait()


def test_an_ended_job_blocks_until_its_restore_is_done(clean_quiesce):
    proc = subprocess.Popen([sys.executable, '-c', 'pass'])
    proc.wait()
    quiesce.begin_pending_restore('ended-job', [proc.pid])
    assert quiesce.reaping() == ['restore:ended-jo']
    quiesce.finish_pending_restore('ended-job')
    assert quiesce.reaping() == []


def test_a_waiter_is_released_when_the_restore_finishes(clean_quiesce):
    quiesce.begin_pending_restore('w', [])
    threading.Timer(0.3, quiesce.finish_pending_restore, args=('w',)).start()
    started = time.monotonic()
    quiesced, pending = quiesce.wait_until_clear(5)
    assert quiesced and pending == []
    assert time.monotonic() - started >= 0.25


def test_a_restore_that_never_finishes_is_given_up_on(clean_quiesce, monkeypatch):
    quiesce.begin_pending_restore('stuck', [])
    assert quiesce.reaping() == ['restore:stuck']
    monkeypatch.setattr(quiesce, 'STUCK_AFTER_S', 0.0)
    time.sleep(0.01)
    assert quiesce.reaping() == []


def test_the_wait_covers_a_full_reap_and_a_full_restore():
    assert executor.QUIESCE_WAIT_S > (process.CLEANUP_MAX_S + 2 * process.TERMINATE_GRACE_S
                                      + safe_state.RESTORE_MAX_S)
    assert executor.SAFE_STATE_REQUEST_TIMEOUT_S > safe_state.RESTORE_MAX_S
