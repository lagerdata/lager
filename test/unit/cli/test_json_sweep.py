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
    'audio': 'audio', 'ble-sniffer': 'ble-sniffer', 'debug': 'debug', 'router': 'router',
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

#: The whole argv (without --box) for a command whose arguments the type
#: fill below gets wrong. A read or actuate command must reach its own work:
#: a usage error from one fails the sweep, so a new command whose arguments
#: the fill cannot guess shows up here.
OVERRIDES = {
    'arm move': ['arm', 'arm1', 'move', '--x', '0', '--y', '200', '--z', '0', '--yes'],
    'ble connect': ['ble', 'connect', 'AA:BB:CC:DD:EE:FF'],
    'console': ['console', 'uart1'],
    'ble disconnect': ['ble', 'disconnect', 'AA:BB:CC:DD:EE:FF'],
    'ble info': ['ble', 'info', 'AA:BB:CC:DD:EE:FF'],
    'debug erase': ['debug', 'debug1', 'erase', '--yes'],
    'policy validate': ['policy', 'validate', 'draft.json'],
    'debug flash': ['debug', 'debug1', 'flash', '--hex', 'f.bin'],
    'debug memrd': ['debug', 'debug1', 'memrd', '0x0', '4'],
    'gpo': ['gpo', 'gpo1', 'high'],
    'hsm blink': ['hsm', 'hsm1', 'blink', '--password-stdin'],
    'hsm objects': ['hsm', 'hsm1', 'objects', '--password-stdin'],
    'hsm pubkey': ['hsm', 'hsm1', 'pubkey', '--id', '5', '--password-stdin'],
    'hsm sign': ['hsm', 'hsm1', 'sign', '--id', '5', '--mechanism', 'ecdsa-sha256',
                 '--data-hex', '00', '--password-stdin'],
    'i2c read': ['i2c', 'i2c1', 'read', '2', '--address', '0x48'],
    'id set': ['id', 'set', '--dut', '0123456789ab'],
    'i2c transfer': ['i2c', 'i2c1', 'transfer', '2', '--address', '0x48', '--data', '0a'],
    'i2c write': ['i2c', 'i2c1', 'write', '0a', '--address', '0x48'],
    'lease': ['lease', '--pool', 'bench', '--', 'true'],
    'python': ['python', 'script.py'],
    'scope display zoom': ['scope', 'scope1', 'display', 'zoom', '2'],
    'scope trigger edge': ['scope', 'scope1', 'trigger', 'edge', '--level', '0.5'],
    'scope stream config': ['scope', 'scope1', 'stream', 'config', '--volts-per-div', '0.5'],
    'spi write': ['spi', 'spi1', 'write', '9f'],
    'webcam record': ['webcam', 'webcam1', 'record', '--out', 'clip.mp4'],
    'webcam snapshot': ['webcam', 'webcam1', 'snapshot', '--out', 'snap.jpg'],
    'webcam start': ['webcam', 'webcam1', 'start'],
    'webcam status': ['webcam', 'webcam1', 'status'],
    'webcam stop': ['webcam', 'webcam1', 'stop'],
    'webcam view': ['webcam', 'webcam1', 'view'],
}

#: What a command reads on stdin (the HSM password).
STDIN = {path: 'password\n' for path in OVERRIDES if path.startswith('hsm ')}

#: Reads that hold the box lock on purpose: they keep an instrument busy for
#: a long time (see ``resolve_box_locked(hold=True)``).
HOLDS_LOCK = {'ble-sniffer capture', 'ble-sniffer rssi', 'ble-sniffer scan'}

#: Commands that pass through the program they run: its stdout, stderr and
#: exit code are the command's (see the exit codes in overview.mdx). Only a
#: crash of lager itself is checked.
PASS_THROUGH = {'python', 'exec', 'lease'}

#: Commands whose stdout is a document, printed as text in JSON mode too, so
#: an agent can read and grep it. Stderr and the exit code are still checked.
TEXT_BY_DESIGN = {'agent guide'}

#: Command -> the plain stderr text it still writes. The JSON-mode backstop
#: (cli.output.json_stderr_backstop) turns that text into JSON, so the
#: command keeps the contract, but only through the backstop. Listed so that
#: a command does not come to rely on it unseen; this list can only shrink.
RELIES_ON_BACKSTOP: dict[str, str] = {}

#: Command (or ``<group> (list)``) -> why it does not keep the contract yet.
#: Remove an entry once the command passes; the test fails until you do.
KNOWN_FAILURES: dict[str, str] = {}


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
        argv = list(OVERRIDES.get(path, argv))
        has_box = any(p.name == 'box' for p in cmd.params)
        if has_box:
            if hasattr(cmd, 'list_commands') and len(path.split()) == 1:
                # A net group: its options go before the net name.
                argv[1:1] = ['--box', BOX]
            else:
                argv += ['--box', BOX]
        cases.append(pytest.param(path, argv, cls, id=path))
        if (len(path.split()) == 1 and path in ROLES
                and getattr(cmd, 'invoke_without_command', False)):
            cases.append(pytest.param(f'{path} (list)', [path, '--box', BOX], 'read',
                                      id=f'{path} (list)'))
    return cases


CASES = _cases()


def _local_json_cases():
    """The read and actuate commands that take their own --json flag."""
    from cli.main import cli as root
    cases = []
    for c in CASES:
        path, argv, cls = c.values
        if cls not in ('read', 'actuate') or path.endswith('(list)') or path in PASS_THROUGH:
            continue
        cmd, ctx = root, click.Context(root)
        for name in path.split():
            cmd = cmd.get_command(ctx, name)
            ctx = click.Context(cmd, parent=ctx)
        if any(isinstance(p, click.Option) and '--json' in p.opts for p in cmd.params):
            cases.append(pytest.param(path, argv + ['--json'], cls, id=path))
    return cases


LOCAL_JSON_CASES = _local_json_cases()

#: Command -> why its own --json does not keep the contract yet (without
#: LAGER_OUTPUT). Can only shrink, as KNOWN_FAILURES.
LOCAL_JSON_KNOWN: dict[str, str] = {}


def test_the_sweep_covers_every_command_in_the_reference():
    swept = {c.values[0] for c in CASES if not c.values[0].endswith('(list)')}
    assert swept == {path for path, _, _ in _gen().walk_commands()}


def test_known_failures_name_real_commands():
    ids = {c.values[0] for c in CASES}
    assert not set(KNOWN_FAILURES) - ids
    assert not set(RELIES_ON_BACKSTOP) - ids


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
        if url.endswith('/binaries/list'):
            return self._resp({'binaries': [], 'host_path': '/opt/bin', 'mounted': True})
        if url.rstrip('/').endswith('/drivers'):
            return self._resp({'drivers': []})
        if '/drivers/' in url:
            return self._resp({'status': 'ok', 'type': 'x', 'nets': [],
                               'manifest': {'type': 'x', 'version': '1', 'actions': {}}})
        if url.endswith('/download-file'):
            resp = self._resp({})
            resp._content = b'\xd4\xc3\xb2\xa1' + b'\0' * 20  # a pcap header
            return resp
        if url.rstrip('/').endswith(':9000/console'):
            return self._resp({'consoles': []})
        if '/console/' in url:
            return self._resp({'net': 'uart1', 'lines': [], 'next_cursor': 0,
                               'truncated': False, 'reason': 'timeout',
                               'state': 'running', 'first_cursor': 0})
        if url.endswith(':9000/id'):
            return self._resp({'success': True, 'net': 'id', 'source': 'virtual',
                               'bench': '3f9a1c0b77e2', 'dut': '77aa01c3d2e4'})
        if url.endswith('/instruments/list'):
            return self._resp([])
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
    ('blufi', 'provision'): {'ssid': 'net', 'staConnName': 'connected', 'success': True},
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
    ('eload', 'range'): {'current_range': 'High', 'current_setting': 1.2},
    ('eload', 'von'): {'von': 2.5, 'von_latch': False},
    ('energy-analyzer', 'read_energy'): {'energy_j': 1.0, 'charge_c': 1.0, 'duration_s': 1.0},
    ('energy-analyzer', 'read_stats'): {'current': {}, 'voltage': {}, 'power': {}},
    ('audio', 'detect'): {'present': True, 'level_dbfs': -40.0, 'threshold_dbfs': -60.0},
    ('audio', 'wait-for-sound'): {'met': True, 'after_s': 0.25},
    ('audio', 'wait-for-silence'): {'met': True, 'after_s': 0.25},
    ('audio', 'record'): {'wav_base64': 'UklGRg==', 'duration_s': 1.0, 'sample_rate': 48000},
    ('hsm', 'info'): {'serial': '1', 'version': '2.4.0'},
    ('i2c', 'scan'): [],
    ('i2c', 'read'): [1, 2],
    ('i2c', 'transfer'): [1, 2],
    ('spi', 'write'): [0],
    ('hsm', 'sign'): {'signature': 'AAAA'},
    ('webcam', 'snapshot'): {'jpeg_base64': '/9j/'},
    ('webcam', 'record'): {'mp4_base64': 'AAAA', 'video': {'width': 640, 'height': 480}},
    ('spi', 'read'): [0],
    ('spi', 'transfer'): [0],
    ('watt-meter', 'all'): {'current': 1.0, 'voltage': 1.0, 'power': 1.0},
    ('webcam', 'start'): {'url': 'http://192.0.2.10:8081/', 'already_running': False},
    ('webcam', 'stop'): {'stopped': True},
    ('webcam', 'status'): {'running': False},
    ('webcam', 'view'): {'zoom': 1.0, 'x': 0.5, 'y': 0.5, 'rotate': 0, 'flip_h': False,
                         'flip_v': False,
                         'region': {'x1': 0.0, 'y1': 0.0, 'x2': 1.0, 'y2': 1.0}},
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
    (tmp_path / 'script.py').write_text('print(1)\n')
    (tmp_path / 'draft.json').write_text('{"mode": "supervised"}\n')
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


def _contract(path, argv, cls, box_name, env=None):
    """Run one command; return the list of ways it breaks the contract."""
    from cli.main import cli as root
    from cli.exit_codes import NAMES, USAGE
    from cli import output
    output.backstop_lines.clear()

    def alarm(*_):
        raise _Hang()
    old = signal.signal(signal.SIGALRM, alarm)
    signal.alarm(10)
    try:
        if box_name != BOX:
            # The error path: the same command line on a box nobody saved.
            argv = [box_name if a == BOX else a for a in argv]
            if '--box' not in argv:
                argv = argv + ['--box', box_name]
        result = CliRunner().invoke(root, argv,
                                    env={'LAGER_OUTPUT': 'json'} if env is None else env,
                                    input=STDIN.get(path, ''))
    except _Hang:
        return ['hang']
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    problems = []
    if output.backstop_lines:
        problems.append('backstop: ' + output.backstop_lines[0][:70])
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        exc = result.exception
        if isinstance(exc, _Hang):
            return ['hang']
        import traceback
        frame = traceback.extract_tb(result.exc_info[2])[-1]
        where = f'{Path(frame.filename).name}:{frame.lineno}'
        problems.append(f'crash at {where}: {type(exc).__name__}: {exc}'[:160])
    if path in PASS_THROUGH:
        return problems
    code = result.exit_code
    if code == USAGE and cls in ('read', 'actuate') and box_name == BOX:
        problems.append('a usage error: the sweep did not reach the command '
                        '(give its arguments in OVERRIDES)')
    if code != 0 and code not in NAMES:
        problems.append(f'exit {code} is not a lager exit code')
    out = result.stdout.strip()
    if code == 0 and path in TEXT_BY_DESIGN:
        pass
    elif code == 0:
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
    backstop = [p for p in problems if p.startswith('backstop: ')]
    problems = [p for p in problems if not p.startswith('backstop: ')]
    if backstop and path not in RELIES_ON_BACKSTOP:
        problems += [f'relies on the stderr backstop ({backstop[0]}): add a die() or warn() '
                     'at the site, or list it in RELIES_ON_BACKSTOP']
    if not backstop and path in RELIES_ON_BACKSTOP:
        pytest.fail(f'lager {path} no longer relies on the stderr backstop: '
                    f'remove it from RELIES_ON_BACKSTOP')
    known = KNOWN_FAILURES.get(path)
    if problems and known is None:
        pytest.fail(f'lager {path} breaks the JSON contract: {problems}')
    if not problems and known is not None:
        pytest.fail(f'lager {path} keeps the JSON contract now: '
                    f'remove it from KNOWN_FAILURES ({known})')


@pytest.mark.parametrize('path, argv, cls', LOCAL_JSON_CASES)
def test_local_json_flag_contract(box, path, argv, cls):
    """A command's own --json gives the same contract as JSON mode."""
    problems = [('relies on the stderr backstop: ' + p[len('backstop: '):])
                if p.startswith('backstop: ') else p
                for p in _contract(path, argv, cls, BOX, env={})]
    if path in TEXT_BY_DESIGN:
        problems = [p for p in problems if p != 'stdout is text']
    known = LOCAL_JSON_KNOWN.get(path)
    if problems and known is None:
        pytest.fail(f'lager {path} --json breaks the JSON contract: {problems}')
    if not problems and known is not None:
        pytest.fail(f'lager {path} --json keeps the JSON contract now: '
                    f'remove it from LOCAL_JSON_KNOWN ({known})')
