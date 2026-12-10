# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
A net name goes into the box's ``/nets/<name>`` URL path quoted.

Unquoted, a ``#`` or ``?`` in the name ends the path early: the HTTP client
drops the fragment or sends the rest as a query string, so the box reads a
shorter name. ``PUT /nets/<name>`` treats a body name that differs from the
path name as a rename and deletes the net the path names, so
``lager router add-net 'uart1#2'`` deleted an unrelated net ``uart1``, and
``lager nets delete 'uart1#2' uart`` deleted ``uart1`` instead.

The fake box parses the URL the way the box's HTTP server does (path only,
percent-decoded), so these tests see the name the box would see.
"""

from __future__ import annotations

import importlib
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import pytest
from click.testing import CliRunner

from test.unit.cli.nets_http_fake import FakeBoxHTTP

UART = {"name": "uart1", "role": "uart", "instrument": "FTDI_FT232H", "pin": "0"}
ODD_NAMES = ["uart1#2", "uart1?x=1"]


@pytest.mark.parametrize("name", ODD_NAMES)
def test_router_add_net_keeps_the_net_its_name_starts_with(lager, fake_box, name):
    box = FakeBoxHTTP()
    box.saved_nets = [dict(UART)]

    def put(url, json=None, **kwargs):
        return box.request("PUT", url, json=json)

    with patch("requests.put", put):
        result = lager("router", "add-net", name, "--address", "192.0.2.1")
    assert result.exit_code == 0, result.output
    names = sorted(n["name"] for n in box.saved_nets)
    assert names == sorted(["uart1", name])


@pytest.mark.parametrize("name", ODD_NAMES)
def test_nets_delete_removes_only_the_named_net(name):
    importlib.import_module("cli.commands.box.nets")
    from cli.commands.box.nets import nets as nets_group

    box = FakeBoxHTTP()
    box.saved_nets = [dict(UART), dict(UART, name=name)]
    with patch("requests.request", box.request), \
         patch("cli.box_storage._check_box_lock", lambda *a, **k: None), \
         patch("cli.box_storage._check_gateway", lambda resp, ip, **k: resp), \
         patch("cli.box_storage.get_box_ip", lambda name: None), \
         patch("cli.gateway_auth.auth_headers_for_box", lambda ip, *a, **k: {}):
        result = CliRunner().invoke(
            nets_group, ["delete", name, "uart", "--box", "192.0.2.9", "--yes"],
            obj=None, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [n["name"] for n in box.saved_nets] == ["uart1"]


@pytest.mark.parametrize("name", ODD_NAMES)
def test_net_tui_save_puts_to_the_whole_name(name):
    import cli.commands.box.net_tui as tui

    sent = []
    with patch.object(tui, "_box_http", lambda dut, method, path, **k: sent.append(path)), \
         patch.object(tui, "_forget_cached_debug_nets", lambda dut: None):
        tui._save_net_http("192.0.2.9", dict(UART, name=name))
    assert unquote(urlsplit("http://box" + sent[0]).path) == f"/nets/{name}"
