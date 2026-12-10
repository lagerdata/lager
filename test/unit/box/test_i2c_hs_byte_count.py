# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The I2C hardware_service adapter and the Aardvark driver refuse a
negative byte count.

``POST /net/command`` passes ``num_bytes`` straight from the request body.
A negative count reached the driver, where the Aardvark backend sized its
receive buffer with it and returned ``[]`` after an address-only
transaction, so the call reported success without reading anything. A box
script calling ``I2CNet.read(addr, -1)`` skips the adapter, so the Aardvark
driver refuses the count itself, as the LabJack U3 driver already does.
"""
import unittest
from unittest import mock

from lager import i2c_hs
from lager.exceptions import I2CBackendError
from lager.protocols.i2c import dispatcher as disp
from lager.protocols.i2c.aardvark_i2c import AardvarkI2C
from lager.protocols.i2c.i2c_net import I2CNet


class RecordingI2C:
    def __init__(self):
        self.calls = []

    def read(self, address, num_bytes):
        self.calls.append(("read", address, num_bytes))
        return [0xAB] * max(num_bytes, 0)

    def write_read(self, address, data, num_bytes):
        self.calls.append(("write_read", address, list(data), num_bytes))
        return [0xCD] * max(num_bytes, 0)


NET = "i2c-byte-count-test"


class ByteCountTests(unittest.TestCase):
    def setUp(self):
        self.drv = RecordingI2C()
        disp._driver_cache[NET] = self.drv
        self.addCleanup(disp._driver_cache.pop, NET, None)
        self.dev = i2c_hs.create_device({"name": NET})

    def test_read_rejects_negative_count(self):
        with self.assertRaises(ValueError):
            self.dev.read(0x48, -1)
        self.assertEqual(self.drv.calls, [])

    def test_write_read_rejects_negative_count(self):
        with self.assertRaises(ValueError):
            self.dev.write_read(0x48, [0x00], -2)
        self.assertEqual(self.drv.calls, [])

    def test_zero_and_positive_counts_pass_through(self):
        self.assertEqual(self.dev.read(0x48, 0), [])
        self.assertEqual(self.dev.read(0x48, 2), [0xAB, 0xAB])
        self.assertEqual(self.dev.write_read(0x48, [0x01], 1), [0xCD])
        self.assertEqual(self.drv.calls[-1], ("write_read", 0x48, [0x01], 1))


class FakeAardvarkModule:
    """Stands in for ``aardvark_py``: every transaction succeeds, and a
    read whose count is not positive returns no data, as the real call does
    after an address-only transaction."""

    def __init__(self):
        self.calls = []

    def array_u08(self, n):
        return [0] * max(n, 0)

    def aa_i2c_read(self, handle, address, flags, rx_array):
        self.calls.append(("read", address))
        return (len(rx_array), rx_array)

    def aa_i2c_write_read(self, handle, address, flags, tx_array, rx_array):
        self.calls.append(("write_read", address))
        return (0, len(tx_array), rx_array, len(rx_array))


AARDVARK_NET = "i2c-aardvark-byte-count-test"


class AardvarkDriverByteCountTests(unittest.TestCase):
    def setUp(self):
        self.aa = FakeAardvarkModule()
        self.drv = AardvarkI2C()
        patches = [
            mock.patch.object(AardvarkI2C, "_get_aa", lambda _self: self.aa),
            mock.patch.object(AardvarkI2C, "_ensure_open", lambda _self: 1),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        disp._driver_cache[AARDVARK_NET] = self.drv
        self.addCleanup(disp._driver_cache.pop, AARDVARK_NET, None)
        self.net = I2CNet(AARDVARK_NET, {"params": {}})

    def test_driver_read_rejects_negative_count(self):
        with self.assertRaises(I2CBackendError):
            self.drv.read(0x48, -1)
        self.assertEqual(self.aa.calls, [])

    def test_driver_write_read_rejects_negative_count(self):
        with self.assertRaises(I2CBackendError):
            self.drv.write_read(0x48, [0x00], -1)
        self.assertEqual(self.aa.calls, [])

    def test_net_read_from_a_script_rejects_negative_count(self):
        with self.assertRaises(I2CBackendError):
            self.net.read(0x48, -1)
        with self.assertRaises(I2CBackendError):
            self.net.write_read(0x48, [0x00], -1)
        self.assertEqual(self.aa.calls, [])

    def test_driver_zero_and_positive_counts_still_transact(self):
        self.assertEqual(self.drv.read(0x48, 2), [0, 0])
        self.assertEqual(self.drv.write_read(0x48, [0x01], 1), [0])
        self.assertEqual(self.aa.calls, [("read", 0x48), ("write_read", 0x48)])


if __name__ == "__main__":
    unittest.main()
