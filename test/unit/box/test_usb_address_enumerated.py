# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""The USB address matching that gates a box service's self-restart.

``self_restart.usb_ids_from_address`` reads the VID, PID and serial out of a
VISA-style USB address, and ``usb_address_enumerated`` answers whether that
device is in an ``enumerated_usb_ids()`` result. A wrong ``True`` lets a
service restart for a device that is not on the bus; a wrong ``False`` stops
the restart that would recover a wedged one, and makes the /nets/state sweep
report the device as unplugged. Pure functions: no sysfs is read here.
"""

import unittest
from unittest.mock import patch

from lager.util import self_restart

ADDR = "USB0::0x05E6::0x2281::4518305::INSTR"
KEY = (0x05E6, 0x2281)


class UsbIdsFromAddressTest(unittest.TestCase):
    def test_reads_vid_pid_and_serial(self):
        self.assertEqual(self_restart.usb_ids_from_address(ADDR),
                         (0x05E6, 0x2281, "4518305"))

    def test_hex_digits_in_either_case(self):
        self.assertEqual(
            self_restart.usb_ids_from_address("USB::0x2a8d::0x1102::MY59001048::INSTR"),
            (0x2A8D, 0x1102, "MY59001048"))

    def test_a_port_slot_comes_back_as_the_serial(self):
        self.assertEqual(
            self_restart.usb_ids_from_address("USB0::0x04D8::0xF2F7::port-1-1.2::INSTR"),
            (0x04D8, 0xF2F7, "port-1-1.2"))

    def test_anything_else_is_three_nones(self):
        for address in (None, "", "TCPIP0::192.0.2.10::INSTR", "ASRL/dev/ttyUSB0::INSTR",
                        "USB0::0x05E6::0x2281::INSTR", "USB0::05E6::2281::X::INSTR"):
            with self.subTest(address=address):
                self.assertEqual(self_restart.usb_ids_from_address(address),
                                 (None, None, None))


class UsbAddressEnumeratedTest(unittest.TestCase):
    def test_unknown_bus_is_unknown(self):
        self.assertIsNone(self_restart.usb_address_enumerated(ADDR, None))

    def test_non_usb_address_is_unknown(self):
        self.assertIsNone(self_restart.usb_address_enumerated(
            "TCPIP0::192.0.2.10::INSTR", {KEY: ["4518305"]}))

    def test_no_device_with_that_vid_pid_is_absent(self):
        self.assertIs(self_restart.usb_address_enumerated(ADDR, {}), False)
        self.assertIs(self_restart.usb_address_enumerated(
            ADDR, {(0x05E6, 0x2280): ["4518305"]}), False)
        self.assertIs(self_restart.usb_address_enumerated(ADDR, {KEY: []}), False)

    def test_matching_serial_is_present(self):
        self.assertIs(self_restart.usb_address_enumerated(
            ADDR, {KEY: ["111", "4518305"]}), True)

    def test_other_serial_of_the_same_model_is_absent(self):
        self.assertIs(self_restart.usb_address_enumerated(
            ADDR, {KEY: ["111", "222"]}), False)

    def test_unreadable_serial_matches_on_vid_pid(self):
        self.assertIs(self_restart.usb_address_enumerated(ADDR, {KEY: [None]}), True)

    def test_port_slot_matches_on_vid_pid_unless_port_slots_is_off(self):
        address = "USB0::0x04D8::0xF2F7::port-1-1.2::INSTR"
        ids = {(0x04D8, 0xF2F7): ["HUBSERIAL"]}
        self.assertIs(self_restart.usb_address_enumerated(address, ids), True)
        self.assertIs(self_restart.usb_address_enumerated(address, ids, port_slots=False),
                      False)


class UsbDeviceEnumeratedTest(unittest.TestCase):
    def test_non_usb_address_never_reads_the_bus(self):
        with patch.object(self_restart, "enumerated_usb_ids",
                          side_effect=AssertionError("bus read")):
            self.assertIsNone(self_restart.usb_device_enumerated("TCPIP0::192.0.2.10::INSTR"))

    def test_port_slot_is_compared_as_a_serial(self):
        address = "USB0::0x04D8::0xF2F7::port-1-1.2::INSTR"
        with patch.object(self_restart, "enumerated_usb_ids",
                          return_value={(0x04D8, 0xF2F7): ["HUBSERIAL"]}):
            self.assertIs(self_restart.usb_device_enumerated(address), False)
        with patch.object(self_restart, "enumerated_usb_ids",
                          return_value={KEY: ["4518305"]}):
            self.assertIs(self_restart.usb_device_enumerated(ADDR), True)


if __name__ == "__main__":
    unittest.main()
