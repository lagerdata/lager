# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The MCC USB-202 library is opt-in per box.

Building it from source was the slowest step of a cold image build (~35%,
nearly five minutes on a typical box) for an instrument few boxes have, so
box.Dockerfile builds it only with `--build-arg LAGER_USB202=1`. A box opts in
with `start_box.sh --with-usb202` or `lager update --with-usb202`; the choice
persists in /etc/lager/with_usb202. What is pinned:
  * the flags set and clear the marker, and the marker alone keeps the choice;
  * a box that never chose, but already uses a USB-202 (a saved net naming
    one, or an MCC device on USB), is turned on rather than silently losing
    the library every image used to carry; --without-usb202 writes an opt-out
    marker so that detection never overrides an explicit choice;
  * the Dockerfile builds uldaq only when the arg is 1, and declares the arg
    just before that step so flipping it reuses every earlier layer;
  * start_box.sh passes the choice to `docker build`, and never pulls the
    pre-built image (built without it) on a box that has it on.
"""

import os
import subprocess
import tempfile
import unittest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
_START_BOX = os.path.join(_REPO, 'box', 'start_box.sh')
_DOCKERFILE = os.path.join(_REPO, 'box', 'lager', 'docker', 'box.Dockerfile')
_TOPIC = 'usb202 option'


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def _extract():
    text = _read(_START_BOX)
    start = text.index(f'# --- BEGIN {_TOPIC}')
    end = text.index(f'# --- END {_TOPIC} ---')
    return text[start:end]


class Usb202OptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.marker = os.path.join(self.tmp.name, 'with_usb202')
        self.off_marker = os.path.join(self.tmp.name, 'without_usb202')
        self.saved_nets = os.path.join(self.tmp.name, 'saved_nets.json')
        self.sysfs = os.path.join(self.tmp.name, 'usb')
        os.makedirs(os.path.join(self.sysfs, '1-1'))
        self._vendor('1d6b')

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, arg=''):
        script = f'WITH_USB202_ARG="{arg}"\n{_extract()}\necho "WITH_USB202=$WITH_USB202"\n'
        env = {**os.environ, 'LAGER_USB202_MARKER': self.marker,
               'LAGER_USB202_OFF_MARKER': self.off_marker,
               'LAGER_SAVED_NETS_FILE': self.saved_nets, 'LAGER_USB_SYSFS': self.sysfs}
        out = subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True, check=True)
        return out.stdout.strip().splitlines()[-1]

    def test_off_by_default(self):
        self.assertEqual(self._run(), 'WITH_USB202=0')
        self.assertFalse(os.path.exists(self.marker))

    def test_with_flag_turns_it_on_and_remembers(self):
        self.assertEqual(self._run('1'), 'WITH_USB202=1')
        self.assertTrue(os.path.exists(self.marker))
        # A later run with no flag keeps it.
        self.assertEqual(self._run(), 'WITH_USB202=1')

    def test_without_flag_turns_it_off_and_forgets(self):
        open(self.marker, 'w').close()
        self.assertEqual(self._run('0'), 'WITH_USB202=0')
        self.assertFalse(os.path.exists(self.marker))
        self.assertEqual(self._run(), 'WITH_USB202=0')

    def _vendor(self, vid):
        with open(os.path.join(self.sysfs, '1-1', 'idVendor'), 'w') as f:
            f.write(vid + '\n')

    def _saved_net(self, instrument):
        with open(self.saved_nets, 'w') as f:
            f.write('[{"name": "ain0", "role": "adc", "instrument": "%s"}]' % instrument)

    def test_a_saved_usb202_net_turns_it_on_and_records_it(self):
        self._saved_net('MCC_USB-202')
        self.assertEqual(self._run(), 'WITH_USB202=1')
        self.assertTrue(os.path.exists(self.marker))

    def test_an_attached_mcc_device_turns_it_on(self):
        self._vendor('09db')
        self.assertEqual(self._run(), 'WITH_USB202=1')
        self.assertTrue(os.path.exists(self.marker))

    def test_other_nets_and_devices_leave_it_off(self):
        self._saved_net('LabJack_T7')
        self._vendor('0cd5')
        self.assertEqual(self._run(), 'WITH_USB202=0')
        self.assertFalse(os.path.exists(self.marker))

    def test_an_explicit_off_survives_an_attached_device(self):
        self._vendor('09db')
        self.assertEqual(self._run('0'), 'WITH_USB202=0')
        self.assertTrue(os.path.exists(self.off_marker))
        # The next plain start does not turn it back on.
        self.assertEqual(self._run(), 'WITH_USB202=0')
        self.assertFalse(os.path.exists(self.marker))
        # --with-usb202 clears the opt-out.
        self.assertEqual(self._run('1'), 'WITH_USB202=1')
        self.assertFalse(os.path.exists(self.off_marker))

    def test_the_image_records_the_choice_in_a_label(self):
        text = _read(_DOCKERFILE)
        self.assertIn('LABEL lager.box="1" lager.usb202="$LAGER_USB202"', text)
        self.assertLess(text.index('ARG LAGER_USB202=0'), text.index('lager.usb202="$LAGER_USB202"'))

    def test_parses_both_flags(self):
        text = _read(_START_BOX)
        self.assertIn('--with-usb202) WITH_USB202_ARG=1 ;;', text)
        self.assertIn('--without-usb202) WITH_USB202_ARG=0 ;;', text)

    def test_build_passes_the_choice_and_never_pulls_with_it_on(self):
        text = _read(_START_BOX)
        self.assertIn('docker build --build-arg "LAGER_USB202=$WITH_USB202"', text)
        guard = text.index('if [ -n "${LAGER_BOX_IMAGE:-}" ] && [ "$WITH_USB202" = "1" ]; then')
        self.assertLess(guard, text.index('elif [ -n "${LAGER_BOX_IMAGE:-}" ] && use_prebuilt_box_image; then'))
        self.assertLess(text.index('# --- END usb202 option ---'), guard)


class DockerfileUsb202Test(unittest.TestCase):
    def test_uldaq_builds_only_when_asked(self):
        text = _read(_DOCKERFILE)
        arg = text.index('ARG LAGER_USB202=0')
        run = text.index('RUN if [ "$LAGER_USB202" != "1" ]; then', arg)
        clone = text.index('git clone --depth 1 --branch v1.2.1 https://github.com/mccdaq/uldaq.git')
        self.assertLess(arg, run)
        self.assertLess(run, clone)
        # Declared just before its step, late in the file: after every slow
        # layer (Rust, pip) and before lager's own files, so flipping it
        # rebuilds only this step and the quick ones after it. At the top it
        # took the Rust and pip layers with it (7m 38s to turn it on).
        self.assertGreater(arg, text.index('cargo install defmt-print'))
        self.assertGreater(arg, text.rindex('pip3 install'))
        self.assertLess(run, text.index('COPY *.py /app/lager/lager/'))

    def test_compiles_on_every_core(self):
        self.assertIn('make -j"$(nproc)"', _read(_DOCKERFILE))


if __name__ == '__main__':
    unittest.main()
