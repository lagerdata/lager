"""Lager Demo Script

Run it on a box with `lager python demo_script.py --box BOX --add-file
nrf_blinky.hex`. The exit code is the result: 0 when the measured voltage is
in range, 1 when it is not or when a step fails. The supply turns off, the
debug probe disconnects and the arm goes home whether the test passes,
fails or stops on an error.
"""

import logging
import sys
import time

from lager import Net, NetType

# Suppress debug logging
logging.disable(logging.WARNING)


def run(supply1, arm1, debug1, usb1, adc1):
    """Do the test steps. Returns True when the measurement passes."""
    # Control robot arm
    print("Positioning arm...")
    print(" Moving to work position...")
    arm1.move_to(200, 350, 50)
    time.sleep(2)  # Wait for arm to reach position
    print(" Returning to home...")
    arm1.go_home()
    time.sleep(2)  # Wait for arm to reach home position (0, 300, 0)

    # Enable power supply
    print("Powering channel 1 to 3.0V...")
    supply1.set_voltage(3.0)
    supply1.enable()
    time.sleep(0.5)

    # Toggle debug probe via USB hub
    print("Resetting debug probe...")
    usb1.disable()
    time.sleep(1)
    usb1.enable()
    time.sleep(2)

    # Erase, reset, and flash firmware
    print("Flashing firmware...")
    print(" Connecting to debug probe...")
    debug1.connect()
    print(" Erasing chip...")
    debug1.erase()
    print(" Resetting device...")
    debug1.reset()
    print(" Flashing firmware...")
    debug1.flash("nrf_blinky.hex")

    # Take voltage measurement
    print("Reading voltage...")
    voltage = adc1.input()
    print(f"Measured: {voltage:.3f}V")
    return 2.95 <= voltage <= 3.05


def cleanup(supply1, arm1, debug1):
    """Put the bench back in a safe state. Each step runs even if one before
    it fails; the first failure is raised at the end."""
    print("Cleaning up...")
    first_error = None
    for step in (supply1.disable, debug1.disconnect, arm1.go_home):
        try:
            step()
        except Exception as exc:  # pylint: disable=broad-except
            print(f" Cleanup step {step.__name__} failed: {exc}")
            first_error = first_error or exc
    if first_error is not None:
        raise first_error


def main():
    # Connect to instruments
    supply1 = Net.get("supply1", type=NetType.PowerSupply)
    arm1 = Net.get("arm1", type=NetType.Arm)
    debug1 = Net.get("debug1", type=NetType.Debug)
    usb1 = Net.get("usb1", type=NetType.Usb)
    adc1 = Net.get("adc1", type=NetType.ADC)

    try:
        passed = run(supply1, arm1, debug1, usb1, adc1)
    finally:
        cleanup(supply1, arm1, debug1)

    # Report result
    print("TEST PASSED!" if passed else "TEST FAILED!")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
