# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Every command keeps the JSON output contract.

The agent guide promises that in JSON output mode (``LAGER_OUTPUT=json``)
stdout holds exactly one JSON object on success and nothing on failure, every
stderr line is ``{"error": ...}`` or ``{"warning": ...}``, the exit code is
one of ``cli.exit_codes``, and a command that only reads takes no box lock.

This test walks the whole Click tree and runs each command against an
in-process fake box:

* read and actuate commands run in full, as an agent runs them;
* admin and interactive commands run on their error path only (an unknown
  box), since an agent does not run them on its own;
* every net group is also run with no net, which lists its nets.

``KNOWN_FAILURES`` lists the commands that do not keep the contract yet,
each with the reason. The test fails for a failure not on the list, and for
an entry on the list that now passes, so the list can only shrink.
"""

from __future__ import annotations

import importlib.util
import json
import signal
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parents[3]
BOX = 'bench-a'
IP = '192.0.2.10'

#: Group name -> the role of the net the fake box has for it.
ROLES = {
    'adc': 'adc', 'dac': 'dac', 'gpi': 'gpio', 'gpo': 'gpio', 'supply': 'power-supply',
    'battery': 'battery', 'eload': 'eload', 'solar': 'solar', 'scope': 'scope',
    'logic': 'logic', 'usb': 'usb', 'uart': 'uart', 'i2c': 'i2c', 'spi': 'spi',
    'watt': 'watt-meter', 'energy': 'energy-analyzer', 'dmm': 'dmm',
    'thermocouple': 'thermocouple', 'arm': 'arm', 'webcam': 'webcam', 'hsm': 'hsm',
    'ble-sniffer': 'ble-sniffer', 'debug': 'debug', 'router': 'router',
    'custom': 'custom',
}
INSTRUMENTS = {
    'scope': 'Picoscope_2000', 'power-supply': 'Keithley_2281S',
    'battery': 'Keithley_2281S', 'eload': 'Rigol_DL3021', 'adc': 'LabJack_T7',
    'dac': 'LabJack_T7', 'gpio': 'LabJack_T7', 'usb': 'Acroname_8Port',
    'debug': 'J-Link', 'uart': 'FTDI', 'i2c': 'LabJack_T7', 'spi': 'LabJack_T7',
    'logic': 'Picoscope_2000', 'webcam': 'UVC', 'arm': 'Dexarm',
}
NET_ARGS = {'net_name', 'netname', 'net', 'name'}

#: Extra arguments for a command whose required arguments the type fill
#: below gets wrong.
OVERRIDES = {
    'ble connect': ['AA:BB:CC:DD:EE:FF'],
    'ble disconnect': ['AA:BB:CC:DD:EE:FF'],
    'ble info': ['AA:BB:CC:DD:EE:FF'],
    'debug memrd': ['0x0', '4'],
}

#: Reads that hold the box lock on purpose: they keep an instrument busy for
#: a long time (see ``resolve_box_locked(hold=True)``).
HOLDS_LOCK = {'ble-sniffer capture', 'ble-sniffer rssi', 'ble-sniffer scan'}

#: Command (or ``<group> (list)``) -> why it does not keep the contract yet.
#: Remove an entry once the command passes; the test fails until you do.
KNOWN_FAILURES: dict[str, str] = {
    'arm enable-motor': 'text on stdout',
    'arm get-acceleration': 'text on stdout',
    'arm move': 'text on stderr: These coordinates are out of bounds:',
    'arm position': 'text on stdout',
    'arm set-acceleration': 'text on stdout',
    'bench export': 'text on stderr: Box <box> does not serve a bench manifest. It needs la',
    'binaries list': 'text on stderr: Error listing binaries: {}',
    'ble connect': 'text on stdout',
    'ble disconnect': 'text on stdout',
    'ble info': 'text on stdout',
    'ble scan': 'text on stdout',
    'ble-sniffer capture': 'text on stdout',
    'ble-sniffer rssi': 'text on stdout',
    'ble-sniffer scan': 'text on stdout',
    'ble-sniffer status': 'text on stdout',
    'ble-sniffer stop': 'text on stdout',
    'blufi connect': 'text on stdout',
    'blufi provision': 'text on stdout',
    'blufi scan': 'text on stdout',
    'blufi status': 'text on stdout',
    'blufi version': 'text on stdout',
    'blufi wifi-scan': 'text on stdout',
    'box-config': 'text on stdout',
    'box-config apt list': 'JSON on stdout, but not one object',
    'box-config audit': 'JSON on stdout, but not one object',
    'box-config cargo list': 'JSON on stdout, but not one object',
    'box-config env list': 'JSON on stdout, but not one object',
    'box-config export': 'text on stdout',
    'box-config mount list': 'JSON on stdout, but not one object',
    'box-config npm list': 'JSON on stdout, but not one object',
    'box-config pip list': 'JSON on stdout, but not one object',
    'box-config udev list': 'JSON on stdout, but not one object',
    'box-config validate': 'text on stdout',
    'box-config volume list': 'JSON on stdout, but not one object',
    'custom': 'text on stderr: Error: this box does not support custom drivers. Updat',
    'debug disconnect': 'a traceback when the debug service refuses the connection',
    'debug flash': 'text on stderr: Error: Provide --hex, --elf, or --bin.',
    'debug gdbserver': "text on stderr: Error: HTTPConnectionPool(host='<box>', port=8765): Ma",
    'debug health': "text on stderr: Error getting health: HTTPConnectionPool(host='<box>',",
    'debug memrd': 'text on stderr: Auto-connecting to debugger...',
    'debug reset': 'text on stderr: Auto-connecting to debugger...',
    'debug status': 'a traceback when the debug service refuses the connection',
    'defaults add': "text on stderr: Error: Box 'no-such-box' not found in saved boxes.",
    'diagnose': "text on stderr: Net 'x' not found on box. Available: adc1, dac1, gpi1,",
    'drivers list': 'text on stderr: Error: this box does not support custom drivers. Updat',
    'drivers show': 'text on stderr: Error: this box does not support custom drivers. Updat',
    'dut add-doc': 'text on stderr: You must supply at least one of --url, --repo-path, --',
    'gpo': 'text on stderr: Error: LEVEL argument required',
    'i2c scan': 'text on stdout',
    'install': "text on stderr: Error: Box 'no-such-box' not found in configuration",
    'install-wheel': 'text on stderr: Error: Wheel file not found: x',
    'logic cursor hide': 'text on stdout',
    'logic cursor move-a': 'text on stdout',
    'logic cursor move-b': 'text on stdout',
    'logic cursor set-a': 'text on stdout',
    'logic cursor set-b': 'text on stdout',
    'logic disable': 'text on stdout',
    'logic enable': 'text on stdout',
    'logic measure dc-neg': 'text on stdout',
    'logic measure dc-pos': 'text on stdout',
    'logic measure freq': 'text on stdout',
    'logic measure period': 'text on stdout',
    'logic measure pw-neg': 'text on stdout',
    'logic measure pw-pos': 'text on stdout',
    'logic start': 'text on stdout',
    'logic start-single': 'text on stdout',
    'logic stop': 'text on stdout',
    'logic trigger edge': 'text on stdout',
    'logic trigger i2c': 'text on stdout',
    'logic trigger pulse': 'text on stdout',
    'logic trigger spi': 'text on stdout',
    'logic trigger uart': 'text on stdout',
    'logs clean': "text on stderr: Error: Box 'no-such-box' not found",
    'logs docker': 'output on stdout when it fails',
    'logs size': 'text on stdout',
    'nets show-script': 'output on stdout when it fails',
    'nets state': 'JSON on stdout, but not one object',
    'router block-internet': 'JSON on stdout, but not one object',
    'router connect': 'JSON on stdout, but not one object',
    'router dhcp-leases': 'JSON on stdout, but not one object',
    'router disable-interface': 'JSON on stdout, but not one object',
    'router enable-interface': 'JSON on stdout, but not one object',
    'router interfaces': 'JSON on stdout, but not one object',
    'router run': 'JSON on stdout, but not one object',
    'router system-info': 'JSON on stdout, but not one object',
    'router wireless-clients': 'JSON on stdout, but not one object',
    'router wireless-interfaces': 'JSON on stdout, but not one object',
    'scope autoscale': 'text on stdout',
    'scope cursor hide': 'text on stdout',
    'scope cursor move-a': 'text on stdout',
    'scope cursor move-b': 'text on stdout',
    'scope cursor set-a': 'text on stdout',
    'scope cursor set-b': 'text on stdout',
    'scope cursor time': 'text on stdout',
    'scope cursor volts': 'text on stdout',
    'scope display zoom': "text on stderr: Error: zoom is a factor from 1 to 1000, or off; got 'x",
    'scope trigger edge': 'text on stderr: Error: give at least one of --mode, --source, --slope,',
    'scope trigger i2c': 'text on stdout',
    'scope trigger pulse': 'text on stdout',
    'scope trigger spi': 'text on stdout',
    'scope trigger uart': 'text on stdout',
    'solar irradiance': 'text on stdout',
    'solar mpp-current': 'text on stdout',
    'solar mpp-voltage': 'text on stdout',
    'solar resistance': 'text on stdout',
    'solar set': 'text on stdout',
    'solar stop': 'text on stdout',
    'solar temperature': 'text on stdout',
    'solar voc': 'text on stdout',
    'spi read': 'text on stdout',
    'spi transfer': 'text on stdout',
    'uart': 'text on stderr: Connecting to uart1: FTDI (1)',
    'uninstall': "text on stderr: Error: Box 'no-such-box' not found in configuration",
    'webcam start-all': 'text on stdout',
    'webcam stop-all': 'text on stdout',
    'webcam url': 'text on stdout',
}


def _gen():
    path = REPO_ROOT / 'tools' / 'gen_agent_commands.py'
    spec = importlib.util.spec_from_file_location('gen_agent_commands', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fill(param):
    t = param.type
    if isinstance(t, click.Choice):
        return str(t.choices[0])
    if isinstance(t, (click.types.IntParamType, click.IntRange)):
        return str(max(1, getattr(t, 'min', None) or 1))
    if isinstance(t, (click.types.FloatParamType, click.FloatRange)):
        return '1.0'
    if isinstance(t, (click.Path, click.File)):
        return 'f.bin'
    return 'x'


def _commands():
    """``(path, argv, cmd)`` for every visible command, argv filled in."""
    from cli.main import cli as root
    gen = _gen()

    def walk(cmd, ctx, path, argv, depth):
        here = list(argv)
        if path:
            here.append(path[-1])
            for p in cmd.params:
                if not isinstance(p, click.Argument):
                    continue
                if p.name in NET_ARGS and path[0] in ROLES:
                    here.append(f'{path[0]}1')
                elif p.required:
                    here.extend([_fill(p)] * (1 if p.nargs in (1, -1) else p.nargs))
        is_group = hasattr(cmd, 'list_commands')
        subs = sorted(cmd.list_commands(ctx)) if is_group and depth < 5 else []
        if path and (not subs or getattr(cmd, 'invoke_without_command', False)):
            opts = []
            for p in cmd.params:
                if isinstance(p, click.Option) and p.required:
                    opts += [p.opts[0], _fill(p)]
            yield ' '.join(path), here + opts, cmd
        for name in subs:
            sub = cmd.get_command(ctx, name)
            if sub is None or not gen._visible(sub):
                continue
            yield from walk(sub, click.Context(sub, parent=ctx), path + [name],
                            here, depth + 1)

    return list(walk(root, click.Context(root), [], [], 0))


def _cases():
    from cli.agent.safety import classify
    cases = []
    for path, argv, cmd in _commands():
        cls = classify(path)
        if path in OVERRIDES:
            argv = argv[:len(path.split())] + OVERRIDES[path]
        cases.append(pytest.param(path, argv, cls, id=path))
        if (len(path.split()) == 1 and path in ROLES
                and getattr(cmd, 'invoke_without_command', False)):
            cases.append(pytest.param(f'{path} (list)', [path], 'read',
                                      id=f'{path} (list)'))
    return cases


CASES = _cases()


def test_the_sweep_covers_every_command_in_the_reference():
    swept = {c.values[0] for c in CASES if not c.values[0].endswith('(list)')}
    assert swept == {path for path, _, _ in _gen().walk_commands()}


def test_known_failures_name_real_commands():
    ids = {c.values[0] for c in CASES}
    assert not set(KNOWN_FAILURES) - ids


class FakeBox:
    """Answers the CLI's box calls in-process, with realistic shapes."""

    def __init__(self):
        self.nets = [{'name': f'{g}1', 'role': r, 'instrument': INSTRUMENTS.get(r, 'Fake'),
                      'address': 'usb:1', 'pin': '1', 'params': {}}
                     for g, r in ROLES.items()]
        self.lock_posts = []
        self.sniffer_kind = None

    @staticmethod
    def _resp(payload, status=200):
        import requests
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(payload).encode()
        resp.headers['Content-Type'] = 'application/json'
        return resp

    def answer(self, url, body):
        body = body or {}
        action = body.get('action')
        where = body.get('role') or url.rstrip('/').split('/')[-2]
        if where == 'ble-sniffer' and action in ('start', 'rssi', 'scan'):
            self.sniffer_kind = None if action == 'start' else action
        value = ANSWERS.get((where, action), 1.0)
        if callable(value):
            value = value(self)
        return {'success': True, 'message': 'done', 'value': value}

    def post(self, url, json=None, **kw):
        if url.endswith('/lock'):
            self.lock_posts.append(url)
            return self._resp({'success': True, 'previous_user': None})
        return self._resp(self.answer(url, json))

    def get(self, url, **kw):
        if url.endswith('/download-file'):
            resp = self._resp({})
            resp._content = b'\xd4\xc3\xb2\xa1' + b'\0' * 20  # a pcap header
            return resp
        if url.endswith('/uart/nets/list'):
            return self._resp({'nets': [n for n in self.nets if n['role'] == 'uart']})
        if url.endswith('/nets/list'):
            return self._resp(self.nets)
        if url.endswith('/lock'):
            return self._resp({'locked': False})
        if url.endswith('/status') or url.endswith('/hello'):
            return self._resp({'version': '0.68.0'})
        return self._resp({}, 404)

    def request(self, method, url, **kw):
        return (self.post if method.upper() == 'POST' else self.get)(url, **kw)

    def run_python(self, ctx, path, box, *a, env=(), callback=None, **kw):
        """A box script: JSON when asked for it, text otherwise."""
        data = {}
        for item in env or ():
            if str(item).startswith('LAGER_COMMAND_DATA='):
                try:
                    data = json.loads(str(item).split('=', 1)[1])
                except ValueError:
                    pass
        params = data.get('params', data) if isinstance(data, dict) else {}
        wants = isinstance(params, dict) and (params.get('json_output') or params.get('json'))
        out = (b'{"status": "success", "value": 1.0}\n' if wants else b'box script text\n')
        if callback is None:
            click.echo(out.decode(), nl=False)
            return None
        from cli.core.utils import StreamDatatypes
        context = None
        for datatype, content in ((StreamDatatypes.STDOUT, out), (StreamDatatypes.EXIT, 0)):
            done, context = callback(datatype, content, context)
            if done:
                return context
        return context


def _sniffer_job(box):
    result = {'devices': [], 'packets': 0, 'duration': 1.0, 'stopped': False}
    return {'job': 'j1', 'kind': box.sniffer_kind, 'net': 'ble-sniffer1', 'state': 'done',
            'file': '/tmp/c.pcap', 'duration': 1.0, 'elapsed': 1.0, 'packets': 0,
            'result': result, 'error': None, 'error_kind': None, 'file_saved': True}


#: (net role or endpoint, action) -> the ``value`` the fake box answers with,
#: where the default 1.0 is not the shape the command reads. The shapes are
#: the ones each command's own tests use.
ANSWERS: dict = {
    ('ble', 'scan'): {'devices': []},
    ('ble', 'info'): {'services': []},
    ('ble', 'connect'): {'services': []},
    ('ble', 'disconnect'): {},
    ('blufi', 'scan'): {'devices': []},
    ('blufi', 'connect'): {'version': '1.0', 'opModeName': 'STA'},
    ('blufi', 'status'): {'opModeName': 'STA', 'staConnName': 'connected'},
    ('blufi', 'version'): {'version': '1.0'},
    ('blufi', 'wifi_scan'): {'networks': []},
    ('ble-sniffer', 'start'): {'job': 'j1'},
    ('ble-sniffer', 'rssi'): {'job': 'j1'},
    ('ble-sniffer', 'scan'): {'job': 'j1'},
    ('ble-sniffer', 'job'): _sniffer_job,
    ('ble-sniffer', 'status'): {'busy': False, 'job': None},
    ('ble-sniffer', 'stop'): {'stopped': False, 'file': None, 'job': None},
    ('eload', 'state'): {'mode': 'CC', 'enabled': False},
    ('energy-analyzer', 'read_energy'): {'energy_j': 1.0, 'charge_c': 1.0, 'duration_s': 1.0},
    ('energy-analyzer', 'read_stats'): {'current': {}, 'voltage': {}, 'power': {}},
    ('hsm', 'info'): {'serial': '1', 'version': '2.4.0'},
    ('i2c', 'scan'): [],
    ('spi', 'read'): [0],
    ('spi', 'transfer'): [0],
    ('watt-meter', 'all'): {'current': 1.0, 'voltage': 1.0, 'power': 1.0},
    ('webcam', 'start'): {'url': 'http://192.0.2.10:8081/', 'already_running': False},
    ('webcam', 'stop'): {'stopped': True},
    ('webcam', 'status'): {'running': False},
}


@pytest.fixture
def box(monkeypatch, tmp_path):
    import sys
    import requests
    import cli.box_storage as bs
    import cli.gateway_auth as ga
    from cli import config as cfg, output

    fake = FakeBox()
    monkeypatch.setenv('LAGER_CONFIG_FILE_DIR', str(tmp_path))
    monkeypatch.setenv('LAGER_NO_UPDATE_CHECK', '1')
    monkeypatch.delenv('LAGER_AUTO_LOCK_DISABLE', raising=False)
    monkeypatch.delenv('LAGER_READ_ONLY', raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'f.bin').write_bytes(b'\0' * 16)
    (tmp_path / '.lager').write_text(json.dumps({'BOXES': {BOX: IP}}))
    cfg._config_cache.clear()
    cfg._config_cache_mtime.clear()
    # The debug net cache is a file in the home directory: keep it here.
    from cli.commands.development.debug import net_cache
    monkeypatch.setattr(net_cache.DebugNetCache, 'CACHE_FILE',
                        tmp_path / 'debug_net_cache.json')
    monkeypatch.setattr(net_cache, '_net_cache', net_cache.DebugNetCache())
    # Record lock takes instead of making them: a real acquire registers an
    # atexit release that would call the (by then unpatched) network.
    monkeypatch.setattr(bs, 'auto_lock_acquire_for_command',
                        lambda ip, label, name, **k: fake.lock_posts.append(name)
                        or (lambda: None))
    monkeypatch.setattr(bs, '_check_gateway', lambda resp, ip, **k: resp)
    monkeypatch.setattr(bs, '_gateway_kwargs', lambda ip: {})
    monkeypatch.setattr(bs, 'get_box_ip', lambda name: IP if name == BOX else None)
    monkeypatch.setattr(ga, 'auth_headers_for_box', lambda ip, *a, **k: {})
    monkeypatch.setattr(ga, 'auth_server_for_box', lambda ip: None)
    monkeypatch.setattr(requests, 'post', fake.post)
    monkeypatch.setattr(requests, 'get', fake.get)
    monkeypatch.setattr(requests, 'request', fake.request)
    # Anything that is not HTTP (the debug service socket, SSH) finds the box
    # refusing the connection at once, instead of waiting out a timeout.
    import socket
    real_connect = socket.socket.connect

    def refuse(sock, address):
        if isinstance(address, tuple) and address and address[0] == IP:
            raise ConnectionRefusedError(61, 'Connection refused')
        return real_connect(sock, address)
    monkeypatch.setattr(socket.socket, 'connect', refuse)
    monkeypatch.setattr(socket, 'create_connection',
                        lambda address, *a, **k: refuse(None, address))
    import subprocess
    real_run, real_popen = subprocess.run, subprocess.Popen

    def _ssh(argv):
        return isinstance(argv, (list, tuple)) and argv and str(argv[0]).endswith(('ssh', 'scp'))

    def run(argv, *a, **k):
        if _ssh(argv):
            return subprocess.CompletedProcess(argv, 255, b'' if not k.get('text') else '',
                                               b'ssh: connect to host: Connection refused'
                                               if not k.get('text') else
                                               'ssh: connect to host: Connection refused')
        return real_run(argv, *a, **k)

    def popen(argv, *a, **k):
        if _ssh(argv):
            return real_popen(['false'], *a, **k)
        return real_popen(argv, *a, **k)
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    import cli.core.version_skew as vs
    monkeypatch.setattr(vs, 'check_and_warn', lambda *a, **k: None)
    for name, mod in list(sys.modules.items()):
        if name.startswith('cli.') and mod is not None and hasattr(mod, 'run_python_internal'):
            monkeypatch.setattr(mod, 'run_python_internal', fake.run_python)
        if name.startswith('cli.') and mod is not None and hasattr(
                mod, 'run_python_internal_get_output'):
            # box_config.py and the like always answer one JSON object.
            monkeypatch.setattr(mod, 'run_python_internal_get_output',
                                lambda *a, **k: b'{"ok": true}\n')
    output.reset_mode()
    yield fake
    output.reset_mode()
    cfg._config_cache.clear()
    cfg._config_cache_mtime.clear()


class _Hang(Exception):
    pass


def _contract(path, argv, cls, box_name):
    """Run one command; return the list of ways it breaks the contract."""
    from cli.main import cli as root
    from cli.exit_codes import NAMES

    def alarm(*_):
        raise _Hang()
    old = signal.signal(signal.SIGALRM, alarm)
    signal.alarm(10)
    try:
        result = CliRunner().invoke(root, argv + ['--box', box_name],
                                    env={'LAGER_OUTPUT': 'json'}, input='')
    except _Hang:
        return ['hang']
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    problems = []
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        exc = result.exception
        if isinstance(exc, _Hang):
            return ['hang']
        import traceback
        frame = traceback.extract_tb(result.exc_info[2])[-1]
        where = f'{Path(frame.filename).name}:{frame.lineno}'
        problems.append(f'crash at {where}: {type(exc).__name__}: {exc}'[:160])
    code = result.exit_code
    if code != 0 and code not in NAMES:
        problems.append(f'exit {code} is not a lager exit code')
    out = result.stdout.strip()
    if code == 0:
        try:
            if not isinstance(json.loads(out), dict):
                problems.append('stdout is JSON but not one object')
        except ValueError:
            problems.append('stdout is text' if out else 'stdout is empty')
    elif out:
        problems.append('stdout is not empty on failure')
    try:
        err = result.stderr
    except ValueError:
        err = ''
    for line in err.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            problems.append(f'stderr is text: {line.strip()[:60]}')
            break
        if not (isinstance(obj, dict) and set(obj) & {'error', 'warning'}):
            problems.append('stderr JSON is not an error or warning')
            break
    return problems


@pytest.mark.parametrize('path, argv, cls', CASES)
def test_json_contract(box, path, argv, cls):
    if cls in ('read', 'actuate'):
        problems = _contract(path, argv, cls, BOX)
        if cls == 'read' and box.lock_posts and path not in HOLDS_LOCK:
            problems.append('a read took the box lock')
    else:
        # Admin and interactive: the error path only, on a box that is not
        # configured. The command must fail with the envelope.
        problems = _contract(path, argv, cls, 'no-such-box')
    known = KNOWN_FAILURES.get(path)
    if problems and known is None:
        pytest.fail(f'lager {path} breaks the JSON contract: {problems}')
    if not problems and known is not None:
        pytest.fail(f'lager {path} keeps the JSON contract now: '
                    f'remove it from KNOWN_FAILURES ({known})')
