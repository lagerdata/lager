# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""The debug service exits promptly on SIGTERM.

Its signal handler called `server.shutdown()` from the main thread -- the
thread inside `serve_forever()` -- and `shutdown()` waits for that loop to
return, so the handler waited on itself forever. The service never exited on
SIGTERM, start-services.sh waited for it, and every container stop sat out
Docker's 10-second timeout before the SIGKILL: 11 s of each box update.

Run for real in a child process (a signal handler cannot be tested in-process
without taking the test runner down with it), with the driver stack stubbed
the way the rest of test/unit/box/ stubs it.
"""

import os
import signal
import subprocess
import sys
import time
import unittest

_BOX = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'box'))

_CHILD = r'''
import sys, types
from unittest.mock import MagicMock

def _make(name):
    mod = types.ModuleType(name)
    mod.__getattr__ = lambda attr: MagicMock()
    mod.__path__ = []
    return mod

for dotted in ['pyvisa', 'pyvisa.constants', 'usb', 'usb.util', 'usb.core', 'pigpio',
               'labjack', 'labjack.ljm', 'nidaqmx', 'bleak', 'serial', 'serial.tools',
               'serial.tools.list_ports', 'pygdbmi', 'pygdbmi.gdbcontroller', 'pygdbmi.constants']:
    parts = dotted.split('.')
    for i in range(1, len(parts) + 1):
        sys.modules.setdefault('.'.join(parts[:i]), _make('.'.join(parts[:i])))

from lager.debug import service
service.purge_legacy_script_file = lambda: None
svc = service.DebugService(host='127.0.0.1', port=0)
import threading
threading.Timer(0.5, lambda: print('READY', flush=True)).start()
svc.start()
print('EXITED', flush=True)
'''


class DebugServiceSigtermTest(unittest.TestCase):
    def test_exits_within_two_seconds_of_sigterm(self):
        env = {**os.environ, 'PYTHONPATH': _BOX}
        child = subprocess.Popen(
            [sys.executable, '-c', _CHILD], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            # The service logs to the same stream; wait for the marker.
            for line in child.stdout:
                if line.strip() == 'READY':
                    break
            else:
                self.fail('the debug service did not start')
            sent = time.monotonic()
            child.send_signal(signal.SIGTERM)
            out, _ = child.communicate(timeout=5)
            elapsed = time.monotonic() - sent
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            self.fail('the debug service did not exit on SIGTERM')
        self.assertEqual(child.returncode, 0, out)
        self.assertIn('EXITED', out)
        self.assertLess(elapsed, 2.0)


if __name__ == '__main__':
    unittest.main()
