# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager usb`'s group-level `--json` reaches the subcommand.

The group declared `--json` but never read it, so `lager usb --json usb3 state`
printed text. A Click group also stops reading its own options at its first
positional, so `lager usb usb3 --json state` exited 2 with "No such command
'--json'". Both spellings now run the subcommand in JSON mode.
"""

import importlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from click.testing import CliRunner

import cli.output as output

# The package re-exports the `usb` group under the module's own name, so
# import the module explicitly.
usb_mod = importlib.import_module("cli.commands.communication.usb")


class UsbGroupJsonTests(unittest.TestCase):
    def setUp(self):
        output.reset_mode()
        self.addCleanup(output.reset_mode)

    def _run(self, args):
        seen = {}

        def fake_action(ctx, box, action, off_time=None, as_json=False):
            seen["action"] = action
            seen["as_json"] = as_json

        with patch.object(usb_mod, "_run_usb_action", side_effect=fake_action), \
                patch("sys.argv", ["lager", "usb", *args]):
            result = CliRunner().invoke(usb_mod.usb, args, obj=SimpleNamespace())
        return result, seen

    def test_json_before_the_net_name_reaches_the_subcommand(self):
        result, seen = self._run(["--json", "usb3", "state"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(seen, {"action": "state", "as_json": True})

    def test_json_after_the_net_name_is_the_group_flag(self):
        result, seen = self._run(["usb3", "--json", "state"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(seen, {"action": "state", "as_json": True})

    def test_without_json_the_subcommand_stays_in_text_mode(self):
        result, seen = self._run(["usb3", "state"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(seen, {"action": "state", "as_json": False})


if __name__ == "__main__":
    unittest.main()
