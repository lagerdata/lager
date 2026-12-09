# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""A negative SPI word count is refused, not turned into a different transfer.

The box takes a word count from the HTTP route, the dispatcher and the
``SPINet`` Python API, none of which pass through the CLI's own refusal.
Box-side, ``transfer`` pads or truncates the data to that count with
``data[:n_words]``, so ``-1`` sent every word but the last; ``read`` built
``[fill] * n_words``, so a negative count ran an empty transaction. Both
reported success. These tests drive the hardware_service adapter, the
dispatcher and ``SPINet`` with a recording driver and assert that nothing
reaches it.
"""
from __future__ import annotations

import contextlib

import pytest
from lager import spi_hs
from lager.exceptions import SPIBackendError
from lager.protocols.spi import dispatcher as spi_disp
from lager.protocols.spi import spi_net


class _RecordingDriver:
    _word_size = 8

    def __init__(self):
        self.calls = []

    def read(self, n_words, fill=0xFF, keep_cs=False):
        self.calls.append(("read", n_words))
        return [fill] * n_words

    def read_write(self, data, keep_cs=False):
        self.calls.append(("read_write", list(data)))
        return list(data)


@pytest.fixture
def drv(monkeypatch):
    d = _RecordingDriver()

    @contextlib.contextmanager
    def _fake_driver_for_call(netname, overrides=None):
        yield d

    monkeypatch.setattr(spi_disp, "_driver_for_call", _fake_driver_for_call)
    return d


def test_adapter_transfer_rejects_negative_count(drv):
    adapter = spi_hs.SPIHardwareAdapter("spi1")
    with pytest.raises(ValueError, match="negative"):
        adapter.transfer([0x01, 0x02, 0x03], n_words=-1)
    assert drv.calls == []


def test_adapter_read_rejects_negative_count(drv):
    adapter = spi_hs.SPIHardwareAdapter("spi1")
    with pytest.raises(ValueError, match="negative"):
        adapter.read(-3)
    assert drv.calls == []


def test_adapter_zero_and_positive_counts_still_work(drv):
    adapter = spi_hs.SPIHardwareAdapter("spi1")
    assert adapter.transfer([1, 2, 3], n_words=2)["words"] == [1, 2]
    assert adapter.transfer([1], n_words=3, fill=0)["words"] == [1, 0, 0]
    assert adapter.transfer([1, 2], n_words=None)["words"] == [1, 2]
    assert adapter.read(0)["words"] == []


def test_dispatcher_transfer_rejects_negative_count(drv):
    with pytest.raises(SPIBackendError, match="negative"):
        spi_disp.transfer("spi1", -1, data=[0x01, 0x02, 0x03])
    assert drv.calls == []


def test_spinet_transfer_rejects_negative_count(monkeypatch):
    d = _RecordingDriver()
    net = spi_net.SPINet.__new__(spi_net.SPINet)
    monkeypatch.setattr(net, "_get_driver", lambda *a, **k: d, raising=False)
    with pytest.raises(SPIBackendError, match="negative"):
        net.transfer(-1, data=[0x01, 0x02, 0x03])
    assert d.calls == []


def test_dispatcher_read_rejects_negative_count(drv):
    with pytest.raises(SPIBackendError, match="negative"):
        spi_disp.read("spi1", -3)
    assert drv.calls == []


def test_dispatcher_read_zero_still_reaches_the_driver(drv, capsys):
    spi_disp.read("spi1", 0)
    assert drv.calls == [("read", 0)]


def _net_with(d, monkeypatch):
    net = spi_net.SPINet.__new__(spi_net.SPINet)
    monkeypatch.setattr(net, "_get_driver", lambda *a, **k: d, raising=False)
    return net


def test_spinet_read_rejects_negative_count(monkeypatch):
    d = _RecordingDriver()
    with pytest.raises(SPIBackendError, match="negative"):
        _net_with(d, monkeypatch).read(-3)
    assert d.calls == []


def test_spinet_zero_and_positive_counts_still_work(monkeypatch):
    d = _RecordingDriver()
    net = _net_with(d, monkeypatch)
    assert net.read(0) == []
    assert net.read(2, fill=0) == [0, 0]
    assert net.transfer(2, data=[1, 2, 3]) == [1, 2]
    assert d.calls == [("read", 0), ("read", 2), ("read_write", [1, 2])]
