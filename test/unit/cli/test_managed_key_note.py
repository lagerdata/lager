# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The key-registration note must not print the box's raw stderr.

On a box whose SSH keys a control plane manages, both registration steps fail
by design: the key directory is root-owned and the sudo grant excludes it. The
stderr from those two steps spans two lines, broke the note's sentence, and
names the registered key file, whose name carries the operator's local user
and host name into any log the note is pasted into. The managed note now gives
a fixed one-line reason; the raw text goes only to a debug-level log. The
unmanaged warning keeps the reason but on one line, with the key name masked.

No real ssh: every box call is faked.
"""

import logging
import unittest
from unittest import mock

from cli.commands.box import ssh_setup

KEY_NAME = "lager-box-alice-alices-laptop.pub"
RAW_STDERR = (
    f"tee: /etc/lager/authorized_keys.d/{KEY_NAME}: Permission denied\n"
    "sudo: a password is required"
)


def _register(*, managed, **kwargs):
    messages = []
    with mock.patch.object(ssh_setup, "register_lager_box_key",
                           lambda _d, **_kw: (False, RAW_STDERR)), \
            mock.patch.object(ssh_setup, "registered_key_name",
                              lambda *_a, **_kw: KEY_NAME), \
            mock.patch.object(ssh_setup, "box_has_control_plane",
                              lambda _d, **_kw: managed), \
            mock.patch.object(ssh_setup, "key_registered_on_box",
                              lambda _d, **_kw: False), \
            mock.patch.object(ssh_setup.click, "secho",
                              lambda msg, **_kw: messages.append(msg)):
        result = ssh_setup.register_or_warn("lagerdata@10.0.0.1", **kwargs)
    return result, "\n".join(messages)


def _reason_line(msg):
    # The sentence that carries the parenthesised reason.
    return msg.splitlines()[0]


class ManagedBoxNote(unittest.TestCase):

    def test_note_gives_a_fixed_reason_not_the_stderr(self):
        ok, msg = _register(managed=True)
        self.assertFalse(ok)
        self.assertIn(ssh_setup.MANAGED_KEY_DIR_REASON, msg)
        self.assertNotIn("Permission denied", msg)
        self.assertNotIn("sudo:", msg)

    def test_note_does_not_name_the_operator_or_machine(self):
        _, msg = _register(managed=True)
        self.assertNotIn(KEY_NAME, msg)
        self.assertNotIn("alice", msg)

    def test_reason_sits_on_the_sentence_line(self):
        _, msg = _register(managed=True)
        first = _reason_line(msg)
        self.assertIn(f"({ssh_setup.MANAGED_KEY_DIR_REASON})", first)

    def test_raw_stderr_goes_to_the_debug_log(self):
        with self.assertLogs(ssh_setup.logger, level=logging.DEBUG) as logs:
            _register(managed=True)
        joined = "\n".join(logs.output)
        self.assertIn("Permission denied", joined)
        self.assertTrue(all(r.levelno == logging.DEBUG for r in logs.records))

    def test_update_without_verbose_still_prints_nothing(self):
        ok, msg = _register(managed=True, quiet_when_managed=True)
        self.assertFalse(ok)
        self.assertEqual(msg, "")


class UnmanagedBoxWarning(unittest.TestCase):

    def test_reason_is_kept_on_one_line(self):
        _, msg = _register(managed=False)
        first = _reason_line(msg)
        self.assertIn("Permission denied; sudo: a password is required", first)
        self.assertIn("It will keep working", first)

    def test_key_name_is_masked(self):
        _, msg = _register(managed=False)
        self.assertNotIn(KEY_NAME, msg)
        self.assertNotIn("alice", msg)
        self.assertIn("lager-box-<this-machine>.pub", msg)

    def test_grant_advice_is_unchanged(self):
        _, msg = _register(managed=False)
        self.assertIn("NOPASSWD", msg)
        self.assertIn("lager-box-*.pub", msg)


class OneLineReason(unittest.TestCase):

    def test_empty_detail_has_a_reason(self):
        self.assertEqual(ssh_setup.one_line_reason(""), "unknown error")

    def test_blank_lines_are_dropped(self):
        with mock.patch.object(ssh_setup, "registered_key_name",
                               lambda *_a, **_kw: KEY_NAME):
            self.assertEqual(ssh_setup.one_line_reason("a\n\n  b  \n"), "a; b")


if __name__ == "__main__":
    unittest.main()
