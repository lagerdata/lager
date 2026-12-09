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
