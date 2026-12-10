# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The USB-202 ADC/DAC/GPIO drivers release the uldaq device every call.

Each operation opens a ``DaqDevice``, and its ``finally`` block disconnects
and releases it. Both calls used to share one ``try``, so a ``disconnect()``
that raised (a unit unplugged mid-operation, a USB error) skipped
``release()`` and leaked the uldaq device handle for the life of the process.
"""

import os
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))

from lager.io.adc import usb202 as adc_usb202
from lager.io.dac import usb202 as dac_usb202
from lager.io.gpio import usb202 as gpio_usb202


_INSTANCES = []


class _FakeDaqDevice:
    def __init__(self, descriptor):
        self.descriptor = descriptor
        self.released = False
        _INSTANCES.append(self)

    def connect(self):
        pass

    def disconnect(self):
        raise RuntimeError('device went away')

    def release(self):
        self.released = True

    def get_ai_device(self):
        return SimpleNamespace(a_in=lambda *a: 1.25)

    def get_ao_device(self):
        return SimpleNamespace(a_out=lambda *a: None)

    def get_dio_device(self):
        return SimpleNamespace(
            d_config_bit=lambda *a: None,
            d_bit_in=lambda *a: 1,
            d_bit_out=lambda *a: None,
        )


_DESCRIPTOR = SimpleNamespace(product_name='USB-202', product_id=299, unique_id='X')
_ANY = SimpleNamespace(DEFAULT=0, USB=0, SINGLE_ENDED=0, BIP10VOLTS=0,
                       UNI5VOLTS=0, AUXPORT=0, INPUT=0, OUTPUT=1)


@pytest.fixture(autouse=True)
def _reset():
    _INSTANCES.clear()
    yield


def _patch(module, **extra):
    names = dict(DaqDevice=_FakeDaqDevice,
                 get_daq_device_inventory=lambda _t: [_DESCRIPTOR],
                 InterfaceType=_ANY, **extra)
    return mock.patch.multiple(module, **names)


def _released():
    assert len(_INSTANCES) == 1
    return _INSTANCES[0].released


def test_adc_input_releases_when_disconnect_raises():
    with _patch(adc_usb202, AiInputMode=_ANY, Range=_ANY):
        assert adc_usb202.USB202ADC('a', 0).input() == 1.25
    assert _released()


def test_dac_output_releases_when_disconnect_raises():
    with _patch(dac_usb202, Range=_ANY, AOutFlag=_ANY):
        dac_usb202.USB202DAC('d', 0).output(1.0)
    assert _released()


def test_gpio_input_releases_when_disconnect_raises():
    with _patch(gpio_usb202, DigitalDirection=_ANY, DigitalPortType=_ANY):
        gpio = gpio_usb202.USB202GPIO('g', 0)
        with mock.patch.object(gpio, '_get_cached_state',
                               return_value={'value': None, 'is_output': False}), \
                mock.patch.object(gpio, '_set_cached_state'):
            assert gpio.input() == 1
    assert _released()


def test_gpio_output_releases_when_disconnect_raises():
    with _patch(gpio_usb202, DigitalDirection=_ANY, DigitalPortType=_ANY):
        gpio = gpio_usb202.USB202GPIO('g', 0)
        with mock.patch.object(gpio, '_set_cached_state'):
            gpio.output(1)
    assert _released()
