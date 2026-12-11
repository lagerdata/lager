# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
`lager box-config audit --since/--tail` -- host-side filter input checks.

The box-side shim is mocked at `_run_box_config_py`, so each test is a pure
CLI exercise: no SSH, no box.

- A `--since` longer than the calendar reaches back (e.g. `1000000d`) used to
  raise an uncaught OverflowError out of the datetime subtraction and print a
  traceback. It now means "every entry".
- `--tail` is documented as "0 for all", but a negative count was passed to
  the box, which clamps it to 0 and returns every entry. It is now refused.
- A malformed `--since` is refused before the box is resolved or asked.
- An entry timestamp with no UTC offset is read as UTC; comparing it with
  the aware cutoff raised a TypeError.
"""
import json
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from cli.commands.box import _shim_verbs as verbs
from cli.commands.box import config as box_config_cli

BOX_IP = "1.2.3.4"
ENTRIES = [
    {"ts": "2001-01-01T00:00:00Z", "verb": "apt-add"},
    {"ts": "2020-06-01T12:00:00+00:00", "verb": "set-applied-hash"},
]


class _Backend:
    def __init__(self, reply):
        self.reply = json.dumps(reply)
        self.calls = []

    def __call__(self, ctx, box, *args, **kwargs):
        self.calls.append(args)
        return self.reply


def _invoke(argv):
    backend = _Backend({"entries": ENTRIES})
    with patch.object(box_config_cli, "_resolve_box", return_value=BOX_IP), \
         patch.object(box_config_cli, "_run_box_config_py", side_effect=backend):
        result = CliRunner().invoke(box_config_cli.box_config, ["audit", *argv])
    return result, backend


class SinceBeyondTheCalendar(unittest.TestCase):
    def test_parse_since_clamps_instead_of_overflowing(self):
        cutoff = box_config_cli._parse_since("1000000d")
        self.assertEqual(cutoff.year, 1)
        self.assertIsNotNone(cutoff.tzinfo)

    def test_parse_since_huge_week_count_clamps(self):
        cutoff = box_config_cli._parse_since("99999999999w")
        self.assertEqual(cutoff.year, 1)

    def test_audit_with_huge_since_lists_every_entry(self):
        result, _ = _invoke(["--since", "1000000d", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIsNone(result.exception)
        self.assertEqual(json.loads(result.output)["entries"], ENTRIES)

    def test_ordinary_since_still_filters(self):
        result, _ = _invoke(["--since", "1h", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output)["entries"], [])


class TailCount(unittest.TestCase):
    def test_negative_tail_is_refused_before_the_box_is_asked(self):
        result, backend = _invoke(["--tail", "-5"])
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertEqual(backend.calls, [])

    def test_zero_tail_still_means_all(self):
        result, backend = _invoke(["--tail", "0", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(backend.calls, [(verbs.AUDIT_TAIL, "0")])


class SinceIsCheckedFirst(unittest.TestCase):
    def test_bad_since_is_refused_before_the_box_is_resolved_or_asked(self):
        backend = _Backend({"entries": ENTRIES})
        with patch.object(box_config_cli, "_resolve_box", return_value=BOX_IP) as resolve, \
             patch.object(box_config_cli, "_run_box_config_py", side_effect=backend):
            result = CliRunner().invoke(box_config_cli.box_config,
                                        ["audit", "--since", "yesterday"])
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("unsupported --since format", result.output)
        resolve.assert_not_called()
        self.assertEqual(backend.calls, [])


class NaiveEntryTimestamp(unittest.TestCase):
    def test_a_timestamp_without_an_offset_reads_as_utc(self):
        import datetime as dt
        t = box_config_cli._entry_timestamp({"ts": "2020-06-01T12:00:00"})
        self.assertEqual(t, dt.datetime(2020, 6, 1, 12, tzinfo=dt.timezone.utc))

    def test_since_filter_with_a_naive_entry_does_not_crash(self):
        naive = [{"ts": "2001-01-01T00:00:00", "verb": "apt-add"}]
        backend = _Backend({"entries": naive})
        with patch.object(box_config_cli, "_resolve_box", return_value=BOX_IP), \
             patch.object(box_config_cli, "_run_box_config_py", side_effect=backend):
            result = CliRunner().invoke(box_config_cli.box_config,
                                        ["audit", "--since", "1000000d", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIsNone(result.exception)
        self.assertEqual(json.loads(result.output)["entries"], naive)


class OddAuditReplies(unittest.TestCase):
    """A reply that is not an object, or entries that are not objects,
    raised AttributeError out of `.get` and printed a traceback."""

    def _run(self, reply, argv=()):
        backend = _Backend(reply)
        with patch.object(box_config_cli, "_resolve_box", return_value=BOX_IP), \
             patch.object(box_config_cli, "_run_box_config_py", side_effect=backend):
            return CliRunner().invoke(box_config_cli.box_config, ["audit", *argv])

    def test_a_non_object_reply_lists_no_entries(self):
        result = self._run(["not", "an", "object"])
        self.assertIsNone(result.exception, result.output)
        self.assertIn("No audit entries.", result.output)

    def test_a_non_list_entries_value_lists_no_entries(self):
        result = self._run({"entries": "oops"})
        self.assertIsNone(result.exception, result.output)
        self.assertIn("No audit entries.", result.output)

    def test_non_object_entries_are_skipped(self):
        reply = {"entries": ["junk", 3, ENTRIES[1]]}
        for argv in ((), ("--verb", "set-applied-hash"), ("--since", "1000000d")):
            result = self._run(reply, argv)
            self.assertIsNone(result.exception, (argv, result.output))
            self.assertIn("set-applied-hash", result.output)
            self.assertNotIn("junk", result.output)



class _VerbBackend:
    """Answers each shim verb with its own reply."""

    def __init__(self, replies):
        self.replies = replies

    def __call__(self, ctx, box, verb, *args, **kwargs):
        return json.dumps(self.replies.get(verb, {}))


def _invoke_verbs(replies, argv):
    with patch.object(box_config_cli, "_resolve_box", return_value=BOX_IP), \
         patch.object(box_config_cli, "_resolve_boxes", return_value=[BOX_IP]), \
         patch.object(box_config_cli, "_run_box_config_py",
                      side_effect=_VerbBackend(replies)):
        return CliRunner().invoke(box_config_cli.box_config, argv)


class ConfigFileNotAnObject(unittest.TestCase):
    """`show` sends box_config.json as it is on disk. A hand-edited file that
    holds valid JSON but not an object used to end every command that reads
    the config with an AttributeError traceback. It is now an error naming
    the file, never read as empty (a writing command would replace it)."""

    COMMANDS = (["show"], ["show", "--json"], ["mount", "list"],
                ["sysctl", "list"], ["diff"], ["status"])

    def test_each_command_names_the_file(self):
        for bad in (["not", "an", "object"], "text", 5):
            for argv in self.COMMANDS:
                result = _invoke_verbs({verbs.SHOW: bad}, argv)
                self.assertEqual(result.exit_code, 1, (bad, argv, result.output))
                self.assertIn(f"box_config.json on {BOX_IP} is not a JSON object",
                              result.output, (bad, argv))
                self.assertNotIsInstance(result.exception, AttributeError, (bad, argv))

    def test_no_config_file_is_unchanged(self):
        result = _invoke_verbs({verbs.SHOW: None}, ["show"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("No box_config.json", result.output)

    def test_diff_reads_a_non_object_snapshot_as_none(self):
        for bad in (["x"], "text", 5):
            result = _invoke_verbs({verbs.SHOW: {}, verbs.APPLIED_SHOW: bad}, ["diff"])
            self.assertIsNone(result.exception, (bad, result.output))
            self.assertIn("No pending changes since last apply.", result.output)
