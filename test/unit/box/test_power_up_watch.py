# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""hardware_service's power-up watch: lager.power_up_watch.

An FTDI part stores no power-up state, so after a power cycle its pins are
pulled-up inputs (HIGH) until something drives them. The watch drives the
declared levels at startup and whenever an FTDI part arrives on the bus, so
nothing has to wait for the next lager command.

Covers the uevent parser, the two arrival sources (kernel uevents and bus
polling), retries, the per-device lock, ``reconcile_part``'s outcomes, and one
end-to-end run: the real watch, reconcile and GPIO driver against a modelled
chip, which comes back from a power cycle at its declared level with no lager
command run. No pyftdi, no hardware, no netlink.
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from lager import power_up_watch as pw
from lager.io.gpio.ft232h_gpio import FT232HGPIO, HOLD_LATENCY
from lager.io.gpio.power_up import ftdi as pu


def uevent(action="add", subsystem="usb", devtype="usb_device", product="403/6014/900"):
    fields = [f"ACTION={action}", f"DEVPATH=/devices/x/1-1", f"SUBSYSTEM={subsystem}",
              f"DEVTYPE={devtype}", f"PRODUCT={product}", "SEQNUM=4242"]
    return (f"{action}@/devices/x/1-1\0" + "\0".join(fields) + "\0").encode()


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class UeventParseTests(unittest.TestCase):

    def test_a_kernel_uevent_is_parsed(self):
        env = pw.parse_uevent(uevent())
        self.assertEqual(env["ACTION"], "add")
        self.assertEqual(env["PRODUCT"], "403/6014/900")

    def test_udev_rebroadcasts_and_garbage_are_ignored(self):
        self.assertIsNone(pw.parse_uevent(b"libudev\0\xfe\xed"))
        self.assertIsNone(pw.parse_uevent(b"no-at-sign\0A=B"))
        self.assertIsNone(pw.parse_uevent(b""))

    def test_only_an_ftdi_device_arriving_counts(self):
        self.assertTrue(pw.is_ftdi_arrival(pw.parse_uevent(uevent())))
        self.assertTrue(pw.is_ftdi_arrival(pw.parse_uevent(uevent(action="bind"))))
        self.assertTrue(pw.is_ftdi_arrival(pw.parse_uevent(uevent(product="0403/6011/800"))))
        for other in (uevent(action="remove"), uevent(devtype="usb_interface"),
                      uevent(subsystem="tty"), uevent(product="cd5/7/0")):
            self.assertFalse(pw.is_ftdi_arrival(pw.parse_uevent(other)))
        self.assertFalse(pw.is_ftdi_arrival(None))


class _WatcherCase(unittest.TestCase):

    def setUp(self):
        self.calls = []
        self.results = []          # queued reconcile results; default {}
        self._bus = frozenset()

    def reconcile(self, lock_for):
        self.calls.append(time.monotonic())
        return self.results.pop(0) if self.results else {}

    def snapshot(self):
        return self._bus

    def watcher(self, uevents=lambda: None, **kw):
        w = pw.PowerUpWatcher(reconcile=self.reconcile, snapshot=self.snapshot,
                              uevents=uevents, poll_s=kw.pop("poll_s", 0.02),
                              safety_poll_s=kw.pop("safety_poll_s", 30.0), **kw)
        w.start()
        self.addCleanup(w.stop)
        return w


class PollSourceTests(_WatcherCase):

    def test_startup_reconciles_then_arms(self):
        w = self.watcher()
        self.assertTrue(wait_for(lambda: w.armed))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(w.status()["source"], "poll")

    def test_a_new_bus_address_reconciles(self):
        w = self.watcher()
        wait_for(lambda: w.armed)
        self._bus = frozenset({("6014", "1", "7", "FT1")})
        self.assertTrue(wait_for(lambda: len(self.calls) == 2))
        time.sleep(0.1)
        self.assertEqual(len(self.calls), 2, "an unchanged bus does not reconcile again")

    def test_a_removal_alone_does_not_reconcile(self):
        self._bus = frozenset({("6014", "1", "7", "FT1")})
        w = self.watcher()
        wait_for(lambda: w.armed)
        self._bus = frozenset()
        time.sleep(0.15)
        self.assertEqual(len(self.calls), 1)


class UeventSourceTests(_WatcherCase):

    def setUp(self):
        super().setUp()
        self.kernel, self.ours = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(self.kernel.close)

    def test_an_ftdi_uevent_reconciles_before_the_poll_would(self):
        w = self.watcher(uevents=lambda: self.ours, safety_poll_s=30.0)
        wait_for(lambda: w.armed)
        self.assertEqual(w.status()["source"], "uevent")
        sent = time.monotonic()
        self.kernel.send(uevent())
        self.assertTrue(wait_for(lambda: len(self.calls) == 2, timeout=1.0))
        self.assertLess(self.calls[1] - sent, 1.0)

    def test_other_uevents_are_ignored(self):
        w = self.watcher(uevents=lambda: self.ours, safety_poll_s=30.0)
        wait_for(lambda: w.armed)
        for raw in (uevent(action="remove"), uevent(subsystem="tty"), b"libudev\0x"):
            self.kernel.send(raw)
        time.sleep(0.2)
        self.assertEqual(len(self.calls), 1)


class RetryTests(_WatcherCase):

    def test_a_failed_part_is_retried_until_it_is_driven(self):
        self.results = [{"ft232h:FT1": {"u": "error: busy"}},
                        {"ft232h:FT1": {"u": "absent"}},
                        {"ft232h:FT1": {"u": "driven"}}]
        w = self.watcher(retry_s=(0.05, 0.05, 0.05))
        self.assertTrue(wait_for(lambda: len(self.calls) == 3))
        time.sleep(0.2)
        self.assertEqual(len(self.calls), 3, "no retry after success")
        self.assertFalse(w.status()["retry_pending"])

    def test_retries_stop_after_the_last_delay(self):
        self.results = [{"d": {"u": "error: x"}}] * 10
        self.watcher(retry_s=(0.02, 0.02))
        time.sleep(0.3)
        self.assertEqual(len(self.calls), 3)

    def test_a_reconcile_that_raises_does_not_stop_the_watch(self):
        boom = mock.Mock(side_effect=[RuntimeError("bus"), {}])
        w = pw.PowerUpWatcher(reconcile=boom, snapshot=self.snapshot,
                              uevents=lambda: None, poll_s=0.02, retry_s=(0.02,))
        w.start()
        self.addCleanup(w.stop)
        self.assertTrue(wait_for(lambda: boom.call_count == 2))
        self.assertTrue(w.armed)


class StartTests(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(pw, "_WATCHER", None)
        p.start()
        self.addCleanup(p.stop)

    def test_disabled_by_environment(self):
        with mock.patch.dict(os.environ, {"LAGER_POWER_UP_WATCH": "0"}):
            self.assertIsNone(pw.start())
        self.assertEqual(pw.status(), {"armed": False, "source": None})

    def test_started_once(self):
        with mock.patch.object(pw, "PowerUpWatcher") as cls:
            cls.return_value.start.return_value = cls.return_value
            first = pw.start(lock_for="L")
            second = pw.start(lock_for="L")
        self.assertIs(first, second)
        cls.assert_called_once_with(lock_for="L")


class DefaultReconcileTests(unittest.TestCase):

    NETS = [
        {"name": "PUMP", "role": "gpio", "instrument": "FTDI_FT232H",
         "address": "USB0::0x0403::0x6014::FT1::INSTR", "pin": 3, "power_up": "low"},
        {"name": "SENSE", "role": "gpio", "instrument": "FTDI_FT232H",
         "address": "USB0::0x0403::0x6014::FT1::INSTR", "pin": 4},
        {"name": "LJ", "role": "gpio", "instrument": "LabJack_T7",
         "address": "USB0::0x0CD5::0x0007::1::INSTR", "pin": "FIO0", "power_up": "low"},
    ]

    def test_only_declared_ftdi_nets_are_reconciled_under_their_lock(self):
        locks = {}

        def lock_for(device_id):
            return locks.setdefault(device_id, threading.Lock())

        seen = []

        def reconcile_part(recs):
            seen.append(([r["name"] for r in recs], locks["ft232h:FT1"].locked()))
            return {"u": "driven"}

        with mock.patch.object(pu, "reconcile_part", reconcile_part):
            results = pw.default_reconcile(lock_for, nets=self.NETS)
        self.assertEqual(seen, [(["PUMP"], True)])
        self.assertEqual(results, {"ft232h:FT1": {"u": "driven"}})
        self.assertFalse(locks["ft232h:FT1"].locked())

    def test_a_busy_device_is_reported_not_waited_on_forever(self):
        lock = mock.Mock()
        lock.acquire.return_value = False
        with mock.patch.object(pu, "reconcile_part") as part:
            results = pw.default_reconcile(lambda _id: lock, nets=self.NETS)
        part.assert_not_called()
        self.assertEqual(results, {"ft232h:FT1": {"*": "error: device busy"}})


class _Chip:
    """The slice of an FT232H the open path touches, as a power-up sees it."""

    def __init__(self):
        self.power_cycle()
        self.present = True

    def power_cycle(self):
        self.latency, self.direction, self.latch = 16, 0, 0xFF

    def adbus(self):
        return (self.latch & self.direction) | (0xFF & ~self.direction)


class _ChipController:
    def __init__(self, chip):
        self.chip = chip
        self.direction = 0
        self._ftdi = types.SimpleNamespace(
            set_latency_timer=lambda v: setattr(chip, "latency", v), usb_dev=None)

    def configure(self, url, direction=0):
        self.direction = self.chip.direction = direction

    def write(self, value):
        self.chip.latch = value

    def set_direction(self, pins, direction):
        self.direction = (self.direction & ~pins) | (pins & direction)
        self.chip.direction = self.direction

    def read(self):
        return self.chip.adbus()

    def close(self):
        pass


class _DriverCase(unittest.TestCase):
    """The real driver, its open path bound to a ``_Chip``."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.chip = _Chip()
        self.drivers = {}
        FT232HGPIO._controllers.clear()
        self.addCleanup(FT232HGPIO._controllers.clear)
        chip = self.chip

        def probe(url):
            return (chip.latency, "FT1") if chip.present else (None, None)

        disp = types.ModuleType("lager.io.gpio.dispatcher")
        disp._dispatcher = mock.MagicMock()
        disp._dispatcher._resolve_net_and_driver.side_effect = (
            lambda name: (self.drivers[name], None))
        import lager.io.gpio as pkg
        for p in (
            mock.patch.object(FT232HGPIO, "_CACHE_FILE", os.path.join(self.tmp.name, "c.json")),
            mock.patch.object(FT232HGPIO, "_LEGACY_CACHE_FILE", ""),
            mock.patch.object(FT232HGPIO, "_get_pyftdi",
                              staticmethod(lambda: (lambda: _ChipController(chip)))),
            mock.patch.object(FT232HGPIO, "_probe_channel", staticmethod(probe)),
            mock.patch.object(FT232HGPIO, "_make_ftdi",
                              staticmethod(lambda: _ChipController(chip)._ftdi)),
            mock.patch.object(pu, "RECORD_FILE", os.path.join(self.tmp.name, "r.json")),
            mock.patch.object(pu, "_fresh_usb_view", lambda: None),
            mock.patch("lager.io.gpio.ft232h_gpio.atexit.register"),
            mock.patch.dict(sys.modules, {"lager.io.gpio.dispatcher": disp}),
            mock.patch.object(pkg, "dispatcher", disp, create=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def net(self, name, pin, level=None):
        self.drivers[name] = FT232HGPIO(name, pin, serial="FT1")
        rec = {"name": name, "role": "gpio", "instrument": "FTDI_FT232H",
               "address": "USB0::0x0403::0x6014::FT1::INSTR", "pin": pin}
        if level:
            rec["power_up"] = level
        return rec

    def declare(self, **levels):
        pu.save_record({f"FT1:A:{pin}": {"level": lv, "net": f"n{pin}"}
                        for pin, lv in ((int(k[1:]), v) for k, v in levels.items())})


class ReconcilePartTests(_DriverCase):

    def test_a_held_channel_is_left_alone(self):
        self.chip.latency = HOLD_LATENCY
        with mock.patch.object(FT232HGPIO, "_ensure_open") as opened:
            out = pu.reconcile_part([self.net("PUMP", 3, "low")])
        opened.assert_not_called()
        self.assertEqual(list(out.values()), ["held"])

    def test_a_power_cycled_channel_is_driven_and_released(self):
        self.declare(p3="low")
        out = pu.reconcile_part([self.net("PUMP", 3, "low")])
        self.assertEqual(list(out.values()), ["driven"])
        self.assertEqual(self.chip.adbus() & 0b1000, 0)
        self.assertEqual(self.chip.latency, HOLD_LATENCY)
        self.assertEqual(FT232HGPIO._controllers, {}, "no claim is kept")

    def test_an_absent_part_and_an_open_failure_are_reported(self):
        self.chip.present = False
        self.assertEqual(list(pu.reconcile_part([self.net("PUMP", 3, "low")]).values()),
                         ["absent"])
        self.chip.present = True
        with mock.patch.object(FT232HGPIO, "_ensure_open",
                               side_effect=RuntimeError("Resource busy")):
            out = pu.reconcile_part([self.net("PUMP", 3, "low")])
        self.assertTrue(list(out.values())[0].startswith("error: "))

    def test_two_nets_on_one_channel_are_opened_once(self):
        with mock.patch.object(FT232HGPIO, "_ensure_open") as opened:
            pu.reconcile_part([self.net("A", 3, "low"), self.net("B", 5, "high")])
        self.assertEqual(opened.call_count, 1)

    def test_the_bus_view_is_refreshed_first(self):
        with mock.patch.object(pu, "_fresh_usb_view") as fresh:
            pu.reconcile_part([self.net("PUMP", 3, "low")])
        fresh.assert_called_once_with()


class EndToEndTests(_DriverCase):
    """The watch, the reconcile and the driver, with no lager command run."""

    def test_a_power_cycled_part_comes_back_at_its_declared_level(self):
        nets = [self.net("PUMP", 3, "low"), self.net("EN", 5, "high")]
        self.declare(p3="low", p5="high")
        # Before the power cycle lager had set PUMP HIGH (a load on).
        self.drivers["PUMP"].output(1)
        FT232HGPIO._controllers.clear()
        self.assertEqual(self.chip.adbus() & 0b1000, 0b1000)

        bus = {"v": frozenset({("6014", "1", "5", "FT1")})}
        w = pw.PowerUpWatcher(
            reconcile=lambda lock_for: pw.default_reconcile(lock_for, nets=nets),
            snapshot=lambda: bus["v"], uevents=lambda: None, poll_s=0.02)
        w.start()
        self.addCleanup(w.stop)
        wait_for(lambda: w.armed)

        self.chip.power_cycle()                      # pins HIGH: inputs, pulled up
        self.assertEqual(self.chip.adbus(), 0xFF)
        bus["v"] = frozenset({("6014", "1", "6", "FT1")})   # re-enumerated

        self.assertTrue(wait_for(lambda: self.chip.latency == HOLD_LATENCY))
        self.assertEqual(self.chip.adbus() & 0b1000, 0, "PUMP back LOW, not its last HIGH")
        self.assertEqual(self.chip.adbus() & 0b100000, 0b100000, "EN driven HIGH")
        self.assertEqual(self.chip.direction & 0b101000, 0b101000)
        outcome = w.status()["last"]["ft232h:FT1"]
        self.assertEqual(list(outcome.values()), ["driven"])

    def test_a_container_restart_with_the_part_powered_moves_nothing(self):
        nets = [self.net("PUMP", 3, "low")]
        self.declare(p3="low")
        self.drivers["PUMP"].output(1)               # held at HIGH on purpose
        FT232HGPIO._controllers.clear()
        w = pw.PowerUpWatcher(
            reconcile=lambda lock_for: pw.default_reconcile(lock_for, nets=nets),
            snapshot=lambda: frozenset(), uevents=lambda: None, poll_s=0.02)
        w.start()
        self.addCleanup(w.stop)
        wait_for(lambda: w.armed)
        self.assertEqual(self.chip.adbus() & 0b1000, 0b1000, "still HIGH, as lager left it")
        self.assertEqual(list(w.status()["last"]["ft232h:FT1"].values()), ["held"])


class BackstopReportTests(unittest.TestCase):

    def test_the_report_reads_the_watch(self):
        with mock.patch.object(pw, "_WATCHER", None):
            self.assertFalse(pu._backstop_armed())
        fake = mock.Mock()
        fake.status.return_value = {"armed": True}
        with mock.patch.object(pw, "_WATCHER", fake):
            self.assertTrue(pu._backstop_armed())


if __name__ == "__main__":
    unittest.main()
