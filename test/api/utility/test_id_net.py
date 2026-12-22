# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The box's ID net, read from a `lager python` script, on real hardware.

Reads the bench and DUT UIDs through ``Net.get(name, type=NetType.Id)`` and
checks what a script can rely on: both UIDs are 12 hex characters or None,
the properties agree with ``read()``, repeated reads agree and are quick,
and a script cannot write them. Also checks that ``lager.bench`` describes
wiring only (no descriptions) and that the run has a run id.

Works with any ID net source: virtual, eeprom or usb. Changes nothing.

Optional environment (pass with --env):
    LAGER_TEST_ID_NET        the ID net's name (default: found by type)
    LAGER_TEST_EXPECT_BENCH  the bench UID the ID net should hold ("none" for unset)
    LAGER_TEST_EXPECT_DUT    the DUT UID the ID net should hold ("none" for unset)

Run via:
    lager python test/api/utility/test_id_net.py --box <BOX>
    lager python test/api/utility/test_id_net.py --box <BOX> \\
        --env LAGER_TEST_EXPECT_BENCH=3f9a1c0b77e2 --env LAGER_TEST_EXPECT_DUT=none
"""

import os
import re
import sys
import time

from lager import Net, NetType, bench

UID = re.compile(r"^[0-9a-f]{12}$")
FAILURES = []


def check(ok, passed, failed):
    if ok:
        print(f"  PASS: {passed}")
    else:
        print(f"  FAIL: {failed}")
        FAILURES.append(failed)
    return ok


def expected(name):
    value = os.environ.get(name)
    if value is None:
        return False, None
    return True, (None if value.strip().lower() == "none" else value.strip().lower())


def main():
    print("=== ID Net Test ===\n")

    print("Test 1: Find the ID net")
    name = os.environ.get("LAGER_TEST_ID_NET")
    if not name:
        id_nets = [n.name for n in bench.nets() if n.net_type == "id"]
        check(len(id_nets) == 1, f"the box has one ID net: {id_nets}",
              f"expected one ID net, found {id_nets}; add one with `lager id add`")
        if len(id_nets) != 1:
            sys.exit(1)
        name = id_nets[0]
    print(f"  ID net: {name}")

    print("\nTest 2: Net.get returns the ID net")
    ident = Net.get(name, type=NetType.Id)
    check(all(hasattr(ident, a) for a in ("read", "bench_uid", "dut_uid", "source")),
          "it has read(), bench_uid, dut_uid and source",
          f"missing members on {type(ident).__name__}")
    check(not any(hasattr(ident, a) for a in ("write", "set", "set_uids")),
          "a script cannot write the UIDs", "the ID net offers a write method")
    check(ident.source in ("virtual", "eeprom", "usb"), f"source is {ident.source}",
          f"unexpected source {ident.source!r}")

    print("\nTest 3: Read both UIDs")
    started = time.monotonic()
    try:
        uids = ident.read()
    except Exception as exc:  # pylint: disable=broad-except
        check(False, "", f"read() raised {type(exc).__name__}: {exc}")
        sys.exit(1)
    elapsed = time.monotonic() - started
    print(f"  bench={uids.get('bench')} dut={uids.get('dut')} ({elapsed * 1000:.0f} ms)")
    check(set(uids) == {"bench", "dut"}, "read() returns bench and dut",
          f"read() returned keys {sorted(uids)}")
    for key in ("bench", "dut"):
        value = uids.get(key)
        check(value is None or bool(UID.match(value)),
              f"{key} is a UID or not set", f"{key} is {value!r}, not a 12-hex UID")
    check(elapsed < 3.0, "the read took under 3 s (a run waits at most 3 s for it)",
          f"the read took {elapsed:.1f} s")

    print("\nTest 4: Properties and repeated reads agree")
    check(ident.bench_uid == uids["bench"] and ident.dut_uid == uids["dut"],
          "bench_uid and dut_uid match read()", "the properties disagree with read()")
    again = [ident.read() for _ in range(3)]
    check(all(r == uids for r in again), "three more reads return the same UIDs",
          f"reads disagree: {again}")

    print("\nTest 5: The expected UIDs")
    for key, env in (("bench", "LAGER_TEST_EXPECT_BENCH"), ("dut", "LAGER_TEST_EXPECT_DUT")):
        given, value = expected(env)
        if not given:
            print(f"  SKIP: {env} not given")
            continue
        check(uids[key] == value, f"{key} is {value}", f"{key} is {uids[key]}, expected {value}")

    print("\nTest 6: lager.bench describes wiring only")
    described = [n.name for n in bench.nets()
                 if any(hasattr(n, a) for a in ("purpose", "notes", "tags", "dut_connection",
                                                "test_hints"))]
    check(not described, "no net carries description fields",
          f"description fields on {described}")

    print("\nTest 7: The run has a run id (its run record names these UIDs)")
    check(bool(os.environ.get("LAGER_RUN_ID")), "LAGER_RUN_ID is set",
          "LAGER_RUN_ID is not set")

    if FAILURES:
        print(f"\n=== ID Net Test FAILED ({len(FAILURES)}) ===")
        sys.exit(1)
    print("\n=== ID Net Test Complete ===")


if __name__ == "__main__":
    main()
