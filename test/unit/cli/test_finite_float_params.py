# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Non-finite numbers (``nan``, ``inf``) are refused before anything is sent.

``float()`` and click's ``FLOAT``/``FloatRange`` accept ``nan`` and ``inf``.
NaN compares false against every bound, so it slipped past range checks
written as comparisons, and ``inf`` passed any range with no upper bound. The
shared types in ``cli.core.param_types`` refuse both; these tests pin the
types themselves, then walk a representative set of converted options and
check each one exits 2 with no request made.
"""
import math

import click
import pytest
import requests
from click.testing import CliRunner

from cli.core.param_types import (
    FINITE_FLOAT,
    FiniteFloatRange,
    parse_finite,
    require_finite,
)

NON_FINITE = ["nan", "NaN", "inf", "-inf", "infinity", "1e400"]


# ---------------------------------------------------------------- the types


@pytest.mark.parametrize("text", NON_FINITE)
def test_parse_finite_refuses(text):
    with pytest.raises(ValueError):
        parse_finite(text)


def test_parse_finite_keeps_finite_values_and_bad_text():
    assert parse_finite("3.3") == 3.3
    assert parse_finite(-2) == -2.0
    with pytest.raises(ValueError):
        parse_finite("abc")


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_require_finite_is_a_usage_error(value):
    with pytest.raises(click.BadParameter) as info:
        require_finite(value, "--timeout")
    assert info.value.exit_code == 2
    assert "--timeout" in info.value.format_message() or \
        info.value.param_hint == "--timeout"


def test_require_finite_passes_finite_and_none():
    assert require_finite(0.0, "x") == 0.0
    assert require_finite(-5, "x") == -5
    assert require_finite(None, "x") is None


@pytest.mark.parametrize("text", NON_FINITE)
def test_finite_float_refuses(text):
    with pytest.raises(click.BadParameter):
        FINITE_FLOAT.convert(text, None, None)


def test_finite_float_matches_click_float_on_finite_input():
    for text in ("0", "-1.5", "2e-6", "1e300"):
        assert FINITE_FLOAT.convert(text, None, None) == \
            click.FLOAT.convert(text, None, None)
    with pytest.raises(click.BadParameter, match="not a valid float"):
        FINITE_FLOAT.convert("abc", None, None)
    # Help text and introspection still see a plain float.
    assert FINITE_FLOAT.name == click.FLOAT.name
    assert isinstance(FINITE_FLOAT, click.types.FloatParamType)


@pytest.mark.parametrize("rng", [
    dict(min=0, max=10),
    dict(min=0, min_open=True),
    dict(min=0),
    dict(min=0, max=10, clamp=True),
])
@pytest.mark.parametrize("text", NON_FINITE)
def test_finite_float_range_refuses(rng, text):
    # click.FloatRange itself passes nan through any bounds, and inf through
    # a range with no upper bound (or clamps it).
    with pytest.raises(click.BadParameter):
        FiniteFloatRange(**rng).convert(text, None, None)


@pytest.mark.parametrize("rng, text", [
    (dict(min=0, max=10), "3"),
    (dict(min=0, max=10), "11"),
    (dict(min=0, min_open=True), "0"),
    (dict(min=0), "0"),
    (dict(min=0, max=10, clamp=True), "12"),
    (dict(min=0.1), "0.05"),
])
def test_finite_float_range_matches_float_range_on_finite_input(rng, text):
    def outcome(t):
        try:
            return t.convert(text, None, None)
        except click.BadParameter as exc:
            return ("error", exc.format_message())

    assert outcome(FiniteFloatRange(**rng)) == outcome(click.FloatRange(**rng))


def test_finite_float_range_help_is_unchanged():
    opt_new = click.Option(["--t"], type=FiniteFloatRange(min=0, max=10))
    opt_old = click.Option(["--t"], type=click.FloatRange(min=0, max=10))
    ctx = click.Context(click.Command("c"))
    assert opt_new.get_help_record(ctx) == opt_old.get_help_record(ctx)


def test_dmm_range_refuses_non_finite():
    from cli.commands.measurement.dmm import _parse_range
    assert _parse_range("20") == 20.0
    for text in ("nan", "inf"):
        with pytest.raises(click.BadParameter):
            _parse_range(text)


def test_custom_driver_float_param_refuses_non_finite():
    from cli.commands.box.nets import _custom_param_value
    assert _custom_param_value("gain", "1.5", {"type": "float"}) == 1.5
    for text in ("nan", "inf"):
        with pytest.raises(click.UsageError):
            _custom_param_value("gain", text, {"type": "float"})


def test_custom_driver_float_option_refuses_non_finite():
    from cli.core.custom_drivers import _click_option
    for spec in ({"type": "float"}, {"type": "float", "min": 0}):
        opt = _click_option("gain", spec)
        with pytest.raises(click.BadParameter):
            opt.type.convert("nan", None, None)
        assert opt.type.convert("1.5", None, None) == 1.5


# ------------------------------------------------- the commands, end to end

# (argv with {v} for the bad value). Each command parses its options before
# it resolves a box, so a refused value never reaches the network.
SWEEP = [
    ["supply", "psu1", "voltage", "3.3", "--ocp", "{v}"],
    ["supply", "psu1", "voltage", "3.3", "--ovp", "{v}"],
    ["supply", "psu1", "current", "0.1", "--ovp", "{v}"],
    ["solar", "sol1", "irradiance", "{v}"],
    ["arm", "arm1", "move-by", "--dx", "{v}", "--yes"],
    ["arm", "arm1", "move", "--x", "0", "--y", "300", "--z", "0",
     "--timeout", "{v}", "--yes"],
    ["energy", "e1", "read", "--duration", "{v}"],
    ["energy", "e1", "stats", "--duration", "{v}"],
    ["watt", "w1", "power", "--duration", "{v}"],
    ["gpi", "g1", "--wait-for", "high", "--timeout", "{v}"],
    ["gpi", "g1", "--wait-for", "high", "--poll-interval", "{v}"],
    ["uart", "u1", "--duration", "{v}"],
    ["debug", "d1", "gdbserver", "--rtt", "--duration", "{v}"],
    ["blufi", "scan", "--timeout", "{v}"],
    ["blufi", "connect", "dev", "--timeout", "{v}"],
    ["blufi", "wifi-scan", "dev", "--scan-timeout", "{v}"],
    ["usb", "usb1", "cycle", "--off-time", "{v}"],
    ["dmm", "dmm1", "--nplc", "{v}"],
    ["logic", "la1", "trigger", "edge", "--level", "{v}"],
    ["logic", "la1", "trigger", "spi", "--timeout", "{v}"],
    ["scope", "sc1", "trigger", "edge", "--level", "{v}"],
    ["scope", "sc1", "trigger", "holdoff", "{v}"],
    ["scope", "sc1", "trigger", "pulse", "--upper", "{v}"],
    ["scope", "sc1", "stream", "config", "-v", "{v}"],
    ["scope", "sc1", "stream", "config", "--trigger-level", "{v}"],
    ["scope", "sc1", "display", "zoom", "2", "--center", "{v}"],
    ["scope", "sc1", "cursor", "time", "0", "{v}"],
]


@pytest.fixture
def no_network(monkeypatch):
    sent = []

    def refuse(self, method, url, *args, **kwargs):
        sent.append((method, url))
        raise AssertionError(f"request sent: {method} {url}")

    monkeypatch.setattr(requests.Session, "request", refuse)
    return sent


@pytest.mark.parametrize("value", ["nan", "inf"])
@pytest.mark.parametrize("argv", SWEEP, ids=lambda a: " ".join(a).replace("{v}", "V"))
def test_non_finite_option_is_a_usage_error_before_any_request(no_network, argv, value):
    from cli.main import cli as root
    args = [a.replace("{v}", value) for a in argv] + ["--box", "10.0.0.5"]
    result = CliRunner().invoke(root, args)
    assert result.exit_code == 2, (args, result.output)
    assert "finite" in result.output, result.output
    assert no_network == []


# Each blufi timeout widens the HTTP timeout by a fixed margin; a negative one
# is refused locally, the same as a non-finite one. Zero is still accepted.
BLUFI_TIMEOUTS = [
    ["blufi", "scan", "--timeout", "{v}"],
    ["blufi", "connect", "dev", "--timeout", "{v}"],
    ["blufi", "provision", "dev", "--ssid", "s", "--password", "p", "--timeout", "{v}"],
    ["blufi", "wifi-scan", "dev", "--timeout", "{v}"],
    ["blufi", "wifi-scan", "dev", "--scan-timeout", "{v}"],
    ["blufi", "status", "dev", "--timeout", "{v}"],
    ["blufi", "version", "dev", "--timeout", "{v}"],
]


@pytest.mark.parametrize("argv", BLUFI_TIMEOUTS, ids=lambda a: " ".join(a).replace("{v}", "V"))
def test_blufi_negative_timeout_is_a_usage_error_before_any_request(no_network, argv):
    from cli.main import cli as root
    args = [a.replace("{v}", "-1") for a in argv] + ["--box", "10.0.0.5"]
    result = CliRunner().invoke(root, args)
    assert result.exit_code == 2, (args, result.output)
    assert "x>=0" in result.output, result.output
    assert no_network == []


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_scope_zoom_factor_refuses_non_finite(no_network, value):
    from cli.main import cli as root
    result = CliRunner().invoke(
        root, ["scope", "sc1", "display", "zoom", value, "--box", "10.0.0.5"])
    assert result.exit_code == 2, result.output
    assert "zoom is a factor" in result.output
    assert no_network == []
