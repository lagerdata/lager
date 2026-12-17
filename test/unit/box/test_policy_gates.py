# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Every path that changes the bench asks the bench policy first.

Each gated path is driven against a policy that refuses, and must answer
403 with ``reason: policy_denied`` before it touches an instrument. The
source guards at the end fail if a gate is removed from its handler, so a
refactor cannot drop one silently.

Also here: the name/address binding of the hard tier, which the policy relies
on. Without it a caller could pair an unrestricted net's name with a
restricted net's instrument.
"""

import inspect
import sys
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

import lager.hardware_service as hw
from lager import policy, safety
from lager.http_handlers import net_command, policy_gate
from lager.http_handlers import supply as supply_handler
from lager.http_handlers import usb as usb_handler

ADDRESS = 'USB0::0x1AB1::0x0E11::FAKE::INSTR'
VBAT = {'name': 'vbat', 'role': 'power-supply', 'instrument': 'Rigol_DP832',
        'address': ADDRESS, 'channel': 1, 'safety_limits': {'max_voltage': 4.3}}
VAUX = {'name': 'vaux', 'role': 'power-supply', 'instrument': 'Rigol_DP832',
        'address': ADDRESS, 'channel': 2}
SCOPE = {'name': 'scope1', 'role': 'scope', 'instrument': 'Rigol_MSO5074',
         'address': 'USB0::SCOPE::INSTR', 'channel': 1}


class FakeNetsCache:
    def __init__(self, records):
        self._records = list(records)

    def get_nets(self):
        return list(self._records)

    def find_by_name(self, name):
        return next((r for r in self._records if r.get('name') == name), None)


def effective(mode='envelope', *, nets=None, protected=(), bindings=None, python=None,
              state='active'):
    return policy.EffectivePolicy(
        state=state, mode=mode, policy_hash='sha256:test', protected=frozenset(protected),
        nets=nets or {}, bindings=bindings or {}, python=python or {},
        error='bad signature' if state == 'invalid' else None)


NO_POLICY = policy.EffectivePolicy()


@pytest.fixture
def use(monkeypatch):
    """use(effective_policy, *saved_nets): what the box sees."""
    def apply(eff, *records):
        monkeypatch.setattr(policy, 'load', lambda now=None: eff)
        monkeypatch.setattr(safety, 'get_nets_cache', lambda: FakeNetsCache(records))
        safety.reset_rate_state()
    return apply


# ---------------------------------------------------------------------------
# /invoke (hardware_service): the hard tier
# ---------------------------------------------------------------------------

class FakeDP800:
    """The real method shapes the DP800 mapper calls over /invoke."""

    def __init__(self):
        self.calls = []

    def set_channel_voltage(self, value, source=None):
        self.calls.append(('set_channel_voltage', value, source))

    def voltage(self, value=None):
        self.calls.append(('voltage', value))
        return 3.3

    def disable_output(self, channel=None):
        self.calls.append(('disable_output', channel))


@pytest.fixture
def dp800():
    device = FakeDP800()
    module = MagicMock(name='fake_dp800_module')
    module.create_device = MagicMock(return_value=device)
    del module.clear_resource_cache
    sys.modules['lager.power.supply.rigol_dp800'] = module
    hw.device_cache.clear()
    yield device
    sys.modules.pop('lager.power.supply.rigol_dp800', None)
    hw.device_cache.clear()


def invoke(net_info, function, args=(), kwargs=None):
    return hw.app.test_client().post('/invoke', json={
        'device': 'rigol_dp800', 'function': function, 'args': list(args),
        'kwargs': kwargs or {}, 'net_info': net_info})


def test_invoke_refuses_a_setpoint_outside_the_envelope(use, dp800):
    use(effective(nets={'vbat': ['enable']}), VBAT)
    resp = invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1}, 'voltage', [3.0])
    assert resp.status_code == 403
    body = resp.get_json()
    assert body['reason'] == 'policy_denied'
    assert body['rule'] == 'not_in_envelope'
    assert body['net'] == 'vbat' and body['action'] == 'set'
    assert dp800.calls == []


def test_invoke_allows_reads_and_listed_actions(use, dp800):
    use(effective(nets={'vbat': ['set']}), VBAT)
    assert invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1}, 'voltage').status_code == 200
    assert invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1},
                  'voltage', [3.0]).status_code == 200


def test_invoke_turning_off_is_allowed_but_not_on_a_protected_net(use, dp800):
    use(effective(), VBAT)
    assert invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1},
                  'disable_output').status_code == 200
    use(effective(protected=['vbat']), VBAT)
    resp = invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1}, 'disable_output')
    assert resp.status_code == 403 and resp.get_json()['rule'] == 'protected_net'


def test_invoke_does_not_gate_measurement_roles(use, dp800):
    use(effective(), SCOPE)
    resp = invoke({'name': 'scope1', 'address': SCOPE['address'], 'channel': 1},
                  'voltage', [1.0])
    assert resp.status_code == 200


def test_invoke_ignores_a_role_claimed_in_the_payload(use, dp800):
    use(effective())
    resp = invoke({'address': 'USB0::UNSAVED::INSTR', 'role': 'scope'}, 'voltage', [3.0])
    assert resp.status_code == 403
    assert resp.get_json()['rule'] == 'net_unidentified'


def test_invoke_without_a_policy_is_unchanged(use, dp800):
    use(NO_POLICY, VAUX)
    assert invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 2},
                  'voltage', [12.0]).status_code == 200


def test_the_signed_limit_beats_the_saved_one(use, dp800):
    use(effective(mode='autonomous', bindings={'vbat': {
        'role': 'power-supply', 'address': ADDRESS, 'channel': 1,
        'safety_limits': {'max_voltage': 3.6}}}), VBAT)
    resp = invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1}, 'voltage', [4.0])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_limit_exceeded'
    assert resp.get_json()['limit'] == 3.6


# --- name, address and channel binding (with or without a policy) ----------

def test_a_name_paired_with_another_nets_address_is_refused(use, dp800):
    other = dict(VAUX, address='USB0::OTHER::INSTR')
    use(NO_POLICY, VBAT, other)
    resp = invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 1}, 'voltage', [24.0])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_net_binding_mismatch'
    assert dp800.calls == []


def test_a_name_paired_with_another_channel_is_refused(use, dp800):
    use(NO_POLICY, VBAT, VAUX)
    resp = invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 1}, 'voltage', [24.0])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_net_binding_mismatch'


def test_a_made_up_name_does_not_shed_the_instruments_limits(use, dp800):
    use(NO_POLICY, VBAT)
    resp = invoke({'name': 'nobody', 'address': ADDRESS, 'channel': 1}, 'voltage', [24.0])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_limit_exceeded'


def test_the_honest_call_still_works(use, dp800):
    use(NO_POLICY, VBAT, VAUX)
    assert invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1},
                  'voltage', [3.7]).status_code == 200
    assert invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 2},
                  'voltage', [12.0]).status_code == 200


def test_the_channel_setters_are_limit_checked(use, dp800):
    use(NO_POLICY, VBAT)
    resp = invoke({'name': 'vbat', 'address': ADDRESS, 'channel': 1},
                  'set_channel_voltage', [24.0, 1])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_limit_exceeded'


def test_a_channel_argument_must_be_the_nets_own(use, dp800):
    use(NO_POLICY, VBAT, VAUX)
    resp = invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 2},
                  'set_channel_voltage', [12.0, 1])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_net_binding_mismatch'
    assert dp800.calls == []
    ok = invoke({'name': 'vaux', 'address': ADDRESS, 'channel': 2},
                'set_channel_voltage', [12.0], {'source': 2})
    assert ok.status_code == 200


def test_under_a_policy_the_signed_bindings_own_each_endpoint(use, dp800):
    # A net added to the (container-writable) saved-nets file after signing,
    # pointed at a signed net's instrument and labelled as a scope.
    intruder = {'name': 'intruder', 'role': 'scope', 'address': ADDRESS, 'channel': 1}
    use(effective(mode='autonomous', bindings={'vbat': {
        'role': 'power-supply', 'address': ADDRESS, 'channel': 1}}), VBAT, intruder)
    resp = invoke({'name': 'intruder', 'address': ADDRESS, 'channel': 1}, 'voltage', [4.0])
    assert resp.status_code == 403
    assert resp.get_json()['reason'] == 'safety_net_binding_mismatch'


def test_invoke_action_classification():
    action = safety.invoke_action
    assert action('voltage', [], {}) is None
    assert action('voltage', [3.3], {}) == 'set'
    assert action('get_channel_limits', [1], {}) is None
    assert action('measure_voltage', [1], {}) is None
    assert action('overvoltage_protection_is_tripped', [1], {}) is None
    assert action('enable_output', [1], {}) == 'enable'
    assert action('disable_output', [1], {}) == 'disable'
    assert action('disable_ovp', [], {}) == 'set'        # protection off is not "off"
    assert action('set_channel_voltage', [3.3, 1], {}) == 'set'
    assert action('something_new', [], {}) == 'set'     # unknown counts as a change


# ---------------------------------------------------------------------------
# The debug service (flash, erase, reset, halt)
# ---------------------------------------------------------------------------

def test_debug_service_answers_the_policys_refusal(use):
    from lager.debug import service
    use(effective(nets={'swd': ['reset']}),
        {'name': 'swd', 'role': 'debug', 'address': 'jlink'})
    handler = MagicMock()
    refused = service.DebugServiceHandler.refused_by_policy(
        handler, {'name': 'swd', 'address': 'jlink'}, 'flash')
    assert refused is True
    status, body = handler.send_json_response.call_args[0]
    assert status == 403 and body['reason'] == 'policy_denied' and body['action'] == 'flash'

    handler.reset_mock()
    assert service.DebugServiceHandler.refused_by_policy(
        handler, {'name': 'swd', 'address': 'jlink'}, 'reset') is False
    handler.send_json_response.assert_not_called()


@pytest.mark.parametrize('method, action', [
    ('handle_flash', 'flash'), ('handle_erase', 'erase'),
    ('handle_reset', 'reset'), ('handle_halt', 'halt'),
])
def test_every_debug_operation_is_gated(method, action):
    from lager.debug import service
    source = inspect.getsource(getattr(service.DebugServiceHandler, method))
    assert f"self.refused_by_policy(net, '{action}')" in source


# ---------------------------------------------------------------------------
# :9000 handlers
# ---------------------------------------------------------------------------

def _client(register):
    app = Flask(__name__)
    register(app)
    return app.test_client()


def test_usb_command_is_refused_before_the_hub(use, monkeypatch):
    use(effective(nets={'hub1': ['disable']}))
    hub = MagicMock()
    monkeypatch.setattr(usb_handler, 'usb_hub', hub)
    client = _client(usb_handler.register_usb_routes)
    resp = client.post('/usb/command', json={'netname': 'hub1', 'action': 'enable'})
    assert resp.status_code == 403 and resp.get_json()['reason'] == 'policy_denied'
    hub.enable.assert_not_called()
    resp = client.post('/usb/command', json={'netname': 'hub1', 'action': 'cycle'})
    assert resp.status_code == 403 and resp.get_json()['action'] == 'cycle'


def test_dfu_download_needs_the_reserved_name(use):
    use(effective())
    client = _client(usb_handler.register_usb_routes)
    resp = client.post('/usb/dfu', json={'action': 'download', 'params': {}})
    assert resp.status_code == 403
    assert resp.get_json()['net'] == policy_gate.RESERVED_DFU


def test_supply_command_is_refused_before_the_proxy(use, monkeypatch):
    use(effective())
    resolve = MagicMock()
    monkeypatch.setattr(supply_handler, '_resolve_supply_proxy', resolve)
    client = _client(supply_handler.register_supply_routes)
    resp = client.post('/supply/command',
                       json={'netname': 'vbat', 'action': 'voltage', 'params': {'value': 3.0}})
    assert resp.status_code == 403 and resp.get_json()['action'] == 'set'
    resolve.assert_not_called()


def test_net_command_gpio_output_is_refused_and_input_is_not(use):
    use(effective())
    nets = [{'name': 'gpio1', 'role': 'gpio', 'instrument': 'labjack_t7', 'pin': 1}]
    client = _client(net_command.register_net_command_routes)
    with patch('lager.http_handlers.net_command.Net') as NetMock:
        NetMock.get_local_nets.return_value = nets
        resp = client.post('/net/command', json={'netname': 'gpio1', 'action': 'output',
                                                 'params': {'level': 1}})
        assert resp.status_code == 403 and resp.get_json()['action'] == 'write'
        resp = client.post('/net/command', json={'netname': 'gpio1', 'action': 'input'})
        assert (resp.get_json() or {}).get('reason') != 'policy_denied'


@pytest.mark.parametrize('role, action, params, expected', [
    ('gpio', 'output_high', {}, 'write'),
    ('dac', 'set', {'value': 1.0}, 'write'),
    ('dac', 'read', {}, None),
    ('eload', 'disable', {}, 'disable'),
    ('arm', 'move', {}, 'move'),
    ('arm', 'position', {}, None),
    ('i2c', 'scan', {}, None),
    ('spi', 'read_write', {}, 'write'),
    ('router', 'reboot', {}, 'set'),
    ('router', 'interfaces', {}, None),
    ('my-custom-driver', 'pulse', {}, 'any'),
    ('my-custom-driver', 'get_reading', {}, None),
])
def test_net_command_action_table(role, action, params, expected):
    assert policy_gate.net_command_action(role, action, params) == expected


def test_power_actions():
    assert policy_gate.power_action('voltage', {'value': 3.3}) == 'set'
    assert policy_gate.power_action('voltage', {}) is None
    assert policy_gate.power_action('state', {}) is None
    assert policy_gate.power_action('enable', {}) == 'enable'
    assert policy_gate.power_action('disable_ocp', {}) == 'set'


# ---------------------------------------------------------------------------
# Inside a script (advisory)
# ---------------------------------------------------------------------------

def test_device_invoke_raises_policy_denied(monkeypatch):
    from lager.nets import device as device_mod
    body = {'error': 'no', 'reason': 'policy_denied', 'rule': 'not_in_envelope',
            'net': 'vbat', 'action': 'set'}
    resp = MagicMock(ok=False, status_code=403)
    resp.json.return_value = body
    monkeypatch.setattr(device_mod._session, 'post', lambda *a, **k: resp)
    with pytest.raises(policy.PolicyDenied) as caught:
        device_mod.Device('rigol_dp800', {'name': 'vbat'}).invoke('voltage', 3.0)
    assert caught.value.rule == 'not_in_envelope'


def test_usb_dispatcher_checks_before_it_loads_anything(use, monkeypatch):
    from lager.automation.usb_hub import dispatcher
    use(effective(protected=['hub3']))
    loader = MagicMock()
    monkeypatch.setattr(dispatcher, '_load_net_definitions', loader)
    with pytest.raises(policy.PolicyDenied):
        dispatcher.disable('hub3')
    loader.assert_not_called()


class FakeGPIO:
    def __init__(self):
        self.calls = []

    def output(self, level):
        self.calls.append(('output', level))

    def input(self):
        return 1


def test_net_guard_wraps_only_under_a_policy(use):
    from lager.nets.constants import NetType
    from lager.nets.policy_guard import PolicyGuardedNet, guard_net
    raw = FakeGPIO()
    use(NO_POLICY)
    assert guard_net('gpio1', NetType.GPIO, raw) is raw
    use(effective(mode='supervised'))
    assert guard_net('gpio1', NetType.GPIO, raw) is raw
    use(effective(nets={'gpio1': ['write']}))
    guarded = guard_net('gpio1', NetType.GPIO, raw)
    assert isinstance(guarded, PolicyGuardedNet)
    guarded.output(1)
    assert guarded.input() == 1
    use(effective())
    guarded = guard_net('gpio1', NetType.GPIO, raw)
    with pytest.raises(policy.PolicyDenied):
        guarded.output(0)
    assert guarded.input() == 1
    assert raw.calls == [('output', 1)]


def test_debug_net_operations_are_decorated():
    from lager.nets import debug_net
    source = inspect.getsource(debug_net)
    for action in ('reset', 'halt', 'flash', 'erase'):
        assert f"@_policy_gated('{action}')" in source


# ---------------------------------------------------------------------------
# Source guards: removing a gate fails here.
# ---------------------------------------------------------------------------

GATES = [
    ('lager.hardware_service', 'invoke', 'policy.PolicyDenied'),
    ('lager.hardware_service', 'invoke', 'safety.check_channel_args('),
    ('lager.http_handlers.supply', 'register_supply_routes', 'policy_gate.refusal('),
    ('lager.http_handlers.supply', 'register_supply_socketio', 'policy_gate.denial('),
    ('lager.http_handlers.battery', 'register_battery_routes', 'policy_gate.refusal('),
    ('lager.http_handlers.battery', 'register_battery_socketio', 'policy_gate.denial('),
    ('lager.http_handlers.usb', 'register_usb_routes', 'policy_gate.refusal('),
    ('lager.http_handlers.net_command', 'register_net_command_routes', 'policy_gate.refusal('),
    ('lager.http_handlers.uart', 'register_uart_socketio', "policy_gate.denial(session.get('netname'), 'send')"),
    ('lager.http_handlers.rtt', 'register_rtt_socketio', "policy_gate.denial(session.get('netname'), 'send')"),
    ('lager.http_handlers.ble', 'handle_command', 'policy_gate.denial(policy_gate.RESERVED_BLE'),
    ('lager.http_handlers.blufi', None, 'policy_gate.denial(policy_gate.RESERVED_BLUFI'),
    ('lager.http_handlers.nets_handler', 'register_nets_routes', 'policy_gate.RESERVED_POWER_UP'),
    ('lager.python.service', None, 'policy.check_python('),
]


@pytest.mark.parametrize('module, function, snippet', GATES)
def test_gate_is_in_place(module, function, snippet):
    import importlib
    mod = importlib.import_module(module)
    source = inspect.getsource(getattr(mod, function) if function else mod)
    assert snippet in source, f'{module}.{function or ""} lost its policy gate'
