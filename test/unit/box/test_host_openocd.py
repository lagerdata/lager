# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""OpenOCD probes, and where the debug servers listen, on a macOS Box.

On a Mac the debug service runs natively in the host agent. Covers the agent
pointing the OpenOCD backend at Homebrew's OpenOCD and its scripts, the
not-found hint naming Homebrew, and the GDB servers (OpenOCD's GDB, telnet
and TCL ports; JLinkGDBServer) listening where the agent listens: this Mac
only for a local Box. Also that a Linux Box keeps every value it had, and
that the debug service reads the agent's address at start, falling back to
this Mac only.

No OpenOCD, J-Link or probe is involved.
"""
import ast
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from lager.debug import api, gdb, gdbserver, jlink, mappings, openocd, service
from lager.host import darwin_debug

BOX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "box")
BREW_EXE = "/opt/homebrew/bin/openocd"
BREW_SCRIPTS = "/opt/homebrew/share/openocd/scripts"


class _Restored(unittest.TestCase):
    """Everything darwin_debug.install changes, put back after each test."""

    def setUp(self):
        for module in (api, gdb, gdbserver, jlink, mappings, openocd, service):
            saved = patch.dict(module.__dict__)
            saved.start()
            self.addCleanup(saved.stop)
        # Lists changed in place need copies of their own.
        for module, name in ((openocd, "OPENOCD_EXE_PATHS"), (openocd, "OPENOCD_SCRIPT_DIRS"),
                             (jlink, "JLINK_EXE_PATHS"),
                             (gdbserver, "JLINK_GDB_SERVER_PATHS")):
            setattr(module, name, list(getattr(module, name)))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)


class LinuxDefaultsTests(unittest.TestCase):
    """A Linux Box never runs darwin_debug: its values are as before."""

    def test_defaults_as_written_in_the_source(self):
        # Read from the files, not the imported modules: other tests in this
        # process may have run the agent's install.
        def constants(relative):
            with open(os.path.join(BOX, "lager", "debug", relative)) as fh:
                tree = ast.parse(fh.read())
            return {node.targets[0].id: ast.literal_eval(node.value)
                    for node in tree.body
                    if isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id.isupper()
                    and isinstance(node.value, (ast.Constant, ast.List))}

        ocd, jlink_server = constants("openocd.py"), constants("gdbserver.py")
        self.assertEqual((ocd["OPENOCD_BIND"], jlink_server["LOCALHOST_ONLY"]), ("0.0.0.0", "0"))
        self.assertIn("apt install openocd", ocd["OPENOCD_INSTALL_HINT"])
        self.assertEqual(ocd["OPENOCD_EXE_PATHS"], ["/usr/bin/openocd", "/usr/local/bin/openocd"])
        self.assertEqual(ocd["OPENOCD_SCRIPT_DIRS"], ["/usr/share/openocd/scripts",
                                                      "/usr/local/share/openocd/scripts"])

    def test_linux_argv_binds_every_interface(self):
        cmd = openocd._build_openocd_command(
            openocd_exe="/usr/bin/openocd", scripts_dir="/usr/share/openocd/scripts",
            address="USB0::0x0D28::0x0204::SER1::INSTR", device="STM32F4x",
            transport="SWD", speed="adaptive", halt=False, gdb_port=2331,
            telnet_port=4444, tcl_port=6666, rtt_telnet_port=9090,
            user_config_path=None, log_file="/tmp/openocd.log")
        self.assertIn("bindto 0.0.0.0", cmd)


class LoopbackTests(unittest.TestCase):
    def test_which_addresses_reach_this_mac_only(self):
        for bind in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            self.assertTrue(darwin_debug.is_loopback(bind), bind)
        for bind in ("0.0.0.0", "::", "192.168.1.5", "100.64.0.1", "", "not-an-address"):
            self.assertFalse(darwin_debug.is_loopback(bind), bind)


class OpenOcdOnTheMacTests(_Restored):
    def test_homebrew_paths_come_first(self):
        darwin_debug.install_openocd("127.0.0.1")
        self.assertEqual(openocd.OPENOCD_EXE_PATHS[:2],
                         [BREW_EXE, "/usr/local/bin/openocd"])
        self.assertEqual(openocd.OPENOCD_SCRIPT_DIRS[:2],
                         [BREW_SCRIPTS, "/usr/local/share/openocd/scripts"])
        # The Debian paths stay, last; nothing is listed twice.
        for paths in (openocd.OPENOCD_EXE_PATHS, openocd.OPENOCD_SCRIPT_DIRS):
            self.assertEqual(len(paths), len(set(paths)))

    def test_installing_twice_changes_nothing_more(self):
        darwin_debug.install_openocd("127.0.0.1")
        once = (list(openocd.OPENOCD_EXE_PATHS), list(openocd.OPENOCD_SCRIPT_DIRS))
        darwin_debug.install_openocd("127.0.0.1")
        self.assertEqual((openocd.OPENOCD_EXE_PATHS, openocd.OPENOCD_SCRIPT_DIRS), once)

    def test_found_where_homebrew_installed_it(self):
        exe = os.path.join(self.tmp.name, "bin", "openocd")
        scripts = os.path.join(self.tmp.name, "share", "openocd", "scripts")
        os.makedirs(os.path.dirname(exe))
        os.makedirs(scripts)
        open(exe, "w").close()
        with patch.object(darwin_debug, "HOMEBREW_PREFIXES", (self.tmp.name,)):
            darwin_debug.install_openocd("127.0.0.1")
        self.assertEqual(openocd.get_openocd_exe_path(), exe)
        self.assertEqual(openocd.get_openocd_script_dir(), scripts)

    def test_local_box_listens_on_this_mac_only(self):
        darwin_debug.install_openocd("127.0.0.1")
        cmd = openocd._build_openocd_command(
            openocd_exe=BREW_EXE, scripts_dir=BREW_SCRIPTS,
            address="USB0::0x0D28::0x0204::SER1::INSTR", device="STM32F4x",
            transport="SWD", speed="adaptive", halt=False, gdb_port=2331,
            telnet_port=4444, tcl_port=6666, rtt_telnet_port=9090,
            user_config_path=None, log_file="/tmp/openocd.log")
        self.assertIn("bindto 127.0.0.1", cmd)
        self.assertNotIn("bindto 0.0.0.0", cmd)

    def test_box_installed_for_other_machines_listens_as_the_agent_does(self):
        darwin_debug.install_openocd("0.0.0.0")
        self.assertEqual(openocd.OPENOCD_BIND, "0.0.0.0")

    def test_not_found_names_homebrew(self):
        darwin_debug.install_openocd("127.0.0.1")
        with patch.object(openocd, "get_openocd_exe_path", return_value=None):
            with self.assertRaises(Exception) as caught:
                openocd.start_openocd_gdbserver(device="STM32F4x")
        self.assertIn("brew install open-ocd", str(caught.exception))
        self.assertNotIn("apt install", str(caught.exception))


class InstallTests(_Restored):
    def _install(self, **kwargs):
        darwin_debug.install(wrapper_dir=self.tmp.name, **kwargs)

    def test_local_box_keeps_jlink_and_openocd_on_this_mac(self):
        self._install(bind="127.0.0.1")
        self.assertEqual((gdbserver.LOCALHOST_ONLY, openocd.OPENOCD_BIND), ("1", "127.0.0.1"))

    def test_no_address_given_means_this_mac_only(self):
        self._install()
        self.assertEqual((gdbserver.LOCALHOST_ONLY, openocd.OPENOCD_BIND), ("1", "127.0.0.1"))

    def test_box_reached_from_elsewhere_listens_everywhere_as_before(self):
        self._install(bind="0.0.0.0")
        self.assertEqual((gdbserver.LOCALHOST_ONLY, openocd.OPENOCD_BIND), ("0", "0.0.0.0"))


class ServeTests(_Restored):
    """The debug service reads the agent's address when it starts."""

    def _serve(self, endpoint_text):
        with open(os.path.join(self.tmp.name, "hostlink.json"), "w") as fh:
            fh.write(endpoint_text)
        seen = {}
        with patch.object(darwin_debug, "install",
                          lambda wrapper_dir=None, bind=None: seen.setdefault("bind", bind)), \
                patch.object(darwin_debug, "require_token"), \
                patch.object(service, "DebugService") as debug_service:
            with patch("lager.hostlink.config.ENDPOINT_FILENAME", "hostlink.json"):
                darwin_debug.serve(1234, self.tmp.name)
        debug_service.assert_called_once()
        return seen["bind"]

    def test_bind_comes_from_the_agent_endpoint(self):
        from lager.hostlink import config

        endpoint = config.Endpoint(port=9000, token="t" * 32, bind="0.0.0.0")
        text = json.dumps({"port": endpoint.port, "token": endpoint.token,
                           "bind": endpoint.bind, "protocol": 1})
        with patch.object(config, "load_endpoint", return_value=endpoint):
            self.assertEqual(self._serve(text), "0.0.0.0")

    def test_unreadable_endpoint_means_this_mac_only(self):
        from lager.hostlink import config

        with patch.object(config, "load_endpoint", side_effect=ValueError("bad file")):
            self.assertEqual(self._serve("{"), config.DEFAULT_BIND)


if __name__ == "__main__":
    unittest.main()
