# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
The bench watchdog must notice a schedule decaying, not just one that stopped.

`bench-watchdog.yml` exists to catch the failure the nightly's own notify jobs
structurally cannot: the night that never runs. It asked one question -- "is the
newest scheduled run more than 26h old?" -- sampled whenever its own `41 */6`
cron fired.

That question has two hours of headroom against a nominal 24h cadence, and
GitHub's scheduled-event queue spends it. The nightly workflow's own comment
records a `:00` cron firing 78 minutes late, which is why it moved off the hour.
Runs then began landing 4.5-5h after the cron, roughly 25h apart -- inside 26h
at most sampling moments. So the watchdog reported green while the cadence
decayed, and on 2026-08-31, when no scheduled run fired at all, it ran at 22:59
and still reported green.

The quantity that actually degrades is the interval between consecutive runs,
and it does not depend on when the watchdog looks. These tests pin the three
signals apart from each other, because they mean different things and a
watchdog that conflates them is how the last one went quiet:

  gap    one missed night (a ~48h interval)
  stale  nothing is arriving at all -- the backstop, because if the cron is
         dead no second run ever arrives to form a gap
  lateness  the cadence slipping later against the declared cron each night,
            which is the leading indicator the old check could not see

The healthy cases matter as much as the alerting ones. A watchdog that cries
wolf gets muted, and a muted watchdog is the state this one was already in.
"""

import importlib.util
import json
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TOOL = REPO_ROOT / "tools" / "bench_schedule_check.py"

_spec = importlib.util.spec_from_file_location("bench_schedule_check", TOOL)
bsc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bsc)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)


def run(hours_ago, event="schedule", status="completed"):
    return {
        "databaseId": int(hours_ago * 100),
        "status": status,
        "event": event,
        "createdAt": (NOW - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z"),
    }


def cadence(spacing_h, count=6, first_age_h=1.0):
    """`count` scheduled runs, `spacing_h` apart, newest `first_age_h` old."""
    return [run(first_age_h + i * spacing_h) for i in range(count)]


CRON = (10, 17)


def punctual(count=6, late_h=0.5):
    """Runs exactly 24h apart, each `late_h` after the cron. Newest first."""
    newest = NOW.replace(hour=CRON[0], minute=CRON[1], second=0, microsecond=0)
    newest += timedelta(hours=late_h)
    if newest > NOW:
        newest -= timedelta(days=1)
    return [
        {"databaseId": i, "status": "completed", "event": "schedule",
         "createdAt": (newest - timedelta(days=i)).isoformat().replace("+00:00", "Z")}
        for i in range(count)
    ]


class TestHealthy:
    def test_a_steady_24h_cadence_is_silent(self):
        assert bsc.check_schedule(punctual(), now=NOW, cron=CRON) == []

    def test_a_single_late_night_does_not_alarm(self):
        """One night in the queue is noise; the mean is what must move."""
        runs = punctual(count=6, late_h=0.5)
        # Push one night 4h past the cron, leaving the rest punctual.
        late = bsc.parse_created(runs[2]) + timedelta(hours=3.5)
        runs[2] = dict(runs[2],
                       createdAt=late.isoformat().replace("+00:00", "Z"))
        assert bsc.check_schedule(runs, now=NOW, cron=CRON) == []

    def test_manual_dispatches_are_ignored(self):
        """Dispatches share the workflow but say nothing about the cron."""
        runs = cadence(24.0) + [run(h, event="workflow_dispatch") for h in (2, 3, 4)]
        assert bsc.check_schedule(runs, now=NOW, cron=CRON) == []


class TestMissedNight:
    def test_a_skipped_night_is_caught_by_the_gap(self):
        runs = [run(1.0), run(1.0 + 48.0), run(1.0 + 72.0), run(1.0 + 96.0)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert any("48.0h gap" in p for p in problems), problems

    def test_the_gap_is_caught_even_when_the_newest_run_is_fresh(self):
        """The old check could not do this: a fresh newest run hid the gap."""
        runs = [run(0.5), run(0.5 + 48.0), run(0.5 + 72.0), run(0.5 + 96.0)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert problems, "a 48h gap must alarm regardless of sampling moment"
        assert not any("old" in p for p in problems), (
            "the newest run is 0.5h old; this must be reported as a gap, not "
            "as staleness"
        )


class TestRecoveredGap:
    """A missed night alarms until the next scheduled night runs, and not after.

    The regression this guards (#568): the gap check reported the largest
    interval anywhere in its 96h lookback. `bench_alert.sh` only ever searches
    for an OPEN issue, so a green nightly closing the alert was followed by the
    next watchdog run filing a new one, every six hours, until the gap aged out.
    """

    #: The ten scheduled nightlies the watchdog read on 2026-09-16, newest first.
    #: A 120.6h gap ends at 09-15 15:01; 09-16 is a normal night after it.
    SEPTEMBER = [
        "2026-09-16T14:58:48Z", "2026-09-15T15:01:05Z", "2026-09-10T14:25:26Z",
        "2026-09-09T14:35:06Z", "2026-09-08T14:31:19Z", "2026-09-07T15:50:20Z",
        "2026-09-06T13:40:31Z", "2026-09-05T13:27:13Z", "2026-09-04T14:20:46Z",
        "2026-09-03T14:33:33Z",
    ]

    @classmethod
    def september(cls, upto):
        """The scheduled runs that existed at `upto`, as the REST API lists them."""
        return [
            {"databaseId": i, "status": "completed", "event": "schedule", "created_at": t}
            for i, t in enumerate(cls.SEPTEMBER)
            if datetime.fromisoformat(t.replace("Z", "+00:00")) <= upto
        ]

    def test_the_gap_alarms_while_it_is_the_newest_interval(self):
        """The watchdog run at 09-15 17:15 was right to file an issue."""
        now = datetime(2026, 9, 15, 17, 15, tzinfo=timezone.utc)
        problems = bsc.check_schedule(self.september(now), now=now, cron=CRON)
        assert any("120.6h gap" in p for p in problems), problems

    def test_the_gap_is_silent_once_the_next_night_has_run(self):
        """The watchdog run at 09-16 17:16 filed #565 for the same gap."""
        now = datetime(2026, 9, 16, 17, 16, tzinfo=timezone.utc)
        runs = self.september(now)
        assert max(g for g, _ in bsc.intervals_hours(bsc.scheduled_runs(runs))) > 120, (
            "the fixture must still hold the old gap, or this test proves nothing"
        )
        assert bsc.check_schedule(runs, now=now, cron=CRON) == []

    def test_a_gap_followed_by_a_normal_night_is_silent(self):
        runs = [run(1.0), run(1.0 + 24.0), run(1.0 + 24.0 + 72.0), run(1.0 + 24.0 + 96.0)]
        assert bsc.check_schedule(runs, now=NOW, cron=CRON) == []

    def test_a_second_missed_night_alarms_again(self):
        """Silence after recovery must not hide the next miss."""
        runs = [run(1.0), run(1.0 + 48.0), run(1.0 + 72.0), run(1.0 + 144.0)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert any("48.0h gap" in p for p in problems), problems

    def test_a_gap_that_ended_long_ago_is_left_to_staleness(self):
        """No run for days: report it once, as stale, not also as an old gap."""
        runs = [run(100.0), run(100.0 + 48.0), run(100.0 + 72.0)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert len(problems) == 1 and "old" in problems[0], problems


class TestStale:
    def test_nothing_arriving_at_all_is_caught_by_staleness(self):
        """A dead cron produces no new run, so gaps alone stay silent forever."""
        runs = cadence(24.0, count=6, first_age_h=40.0)
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert any("40.0h old" in p for p in problems), problems

    def test_no_scheduled_runs_at_all_is_reported(self):
        runs = [run(h, event="workflow_dispatch") for h in (1, 2, 3)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert len(problems) == 1
        assert "no scheduled nightly run" in problems[0]


class TestLateness:
    """The signal that carries the degradation, and the reason it is not spacing.

    Reported, never alerted: see WHY LATENESS IS REPORT-ONLY in the tool. The
    tests here assert the measurement still works; TestLatenessIsReportOnly
    below asserts it cannot page on its own.
    """

    def test_a_sustained_late_cadence_is_reported(self):
        """Runs landing ~5h after the cron, on time relative to each other."""
        runs = [run(1.0 + i * 24.0 - 4.6) for i in range(6)]
        warnings = bsc.check_lateness(runs, now=NOW, cron=CRON)
        assert any("degrading" in w for w in warnings), warnings

    def test_punctual_runs_are_silent(self):
        """Healthy nights land within about half an hour of the cron."""
        runs = punctual(count=6, late_h=0.5)
        assert bsc.check_schedule(runs, now=NOW, cron=CRON) == []
        assert bsc.check_lateness(runs, now=NOW, cron=CRON) == []

    def test_spacing_alone_would_have_missed_it(self):
        """The reason this check is lateness and not interval arithmetic.

        A schedule that slips a fixed amount and then holds is perfectly
        spaced -- every interval is exactly 24h -- while every run is hours
        late. An interval-based check is blind to this by construction.
        """
        runs = punctual(count=6, late_h=6.0)
        gaps = [g for g, _ in bsc.intervals_hours(bsc.scheduled_runs(runs))]
        assert all(abs(g - 24.0) < 0.01 for g in gaps), gaps
        warnings = bsc.check_lateness(runs, now=NOW, cron=CRON)
        assert any("degrading" in w for w in warnings), warnings

    def test_too_few_runs_to_average_reports_nothing(self):
        runs = punctual(count=2, late_h=6.0)
        assert bsc.check_lateness(runs, now=NOW, cron=CRON) == []


class TestLatenessIsReportOnly:
    """Lateness must never be the sole reason an issue gets filed.

    The regression this guards: lateness lived in the same `problems` list as
    gap and stale, and `main()` exits 1 on any non-empty `problems`. Since the
    queue delay is permanent and unfixable from this repository, that filed a
    new `bench-alert` issue roughly every night -- `bench_alert.sh` only ever
    searches for an OPEN issue, so the recovery job closing one guaranteed the
    next watchdog run created another.
    """

    def test_a_badly_late_but_otherwise_healthy_schedule_is_not_a_problem(self):
        """Every night present and evenly spaced, all of them hours late."""
        runs = punctual(count=6, late_h=9.0)
        assert bsc.check_schedule(runs, now=NOW, cron=CRON) == [], (
            "lateness alone must not reach the problems list -- that is what "
            "filed an issue every night"
        )
        assert bsc.check_lateness(runs, now=NOW, cron=CRON), (
            "...but it must still be measured and reported"
        )

    def test_lateness_does_not_suppress_a_real_problem(self):
        """A missed night still alarms while the schedule is also late."""
        runs = [run(1.0 + 9.0), run(1.0 + 9.0 + 48.0),
                run(1.0 + 9.0 + 72.0), run(1.0 + 9.0 + 96.0)]
        problems = bsc.check_schedule(runs, now=NOW, cron=CRON)
        assert any("gap" in p for p in problems), problems

    def test_the_cron_is_read_from_the_workflow_not_hardcoded(self):
        """A cron change must move this check with it, not silently diverge."""
        assert bsc.cron_hour_minute() == (10, 17)


class TestParsing:
    def test_the_rest_api_timestamp_field_is_accepted(self):
        """gh run list emits createdAt; the REST API emits created_at."""
        r = run(1.0)
        r["created_at"] = r.pop("createdAt")
        assert bsc.parse_created(r) == NOW - timedelta(hours=1.0)

    def test_a_run_with_no_timestamp_raises_rather_than_scoring_zero(self):
        with pytest.raises(ValueError):
            bsc.parse_created({"event": "schedule"})

    def test_runs_are_ordered_by_time_not_by_list_position(self):
        """Never assume the query returned them sorted."""
        runs = [run(49.0), run(1.0), run(25.0)]
        ages = [bsc.parse_created(r) for r in bsc.scheduled_runs(runs)]
        assert ages == sorted(ages, reverse=True)


class TestRunHealth:
    """The two checks that were already right; kept, and now covered."""

    def test_a_long_queued_run_means_the_runner_is_offline(self):
        runs = [run(4.0, status="queued")]
        problems = bsc.check_run_health(runs, now=NOW)
        assert any("QUEUED for 4.0h" in p for p in problems), problems

    def test_a_run_past_every_job_timeout_is_reported(self):
        runs = [run(6.0, status="in_progress")]
        problems = bsc.check_run_health(runs, now=NOW)
        assert any("RUNNING for 6.0h" in p for p in problems), problems

    def test_a_briefly_queued_run_is_normal(self):
        assert bsc.check_run_health([run(0.5, status="queued")], now=NOW) == []

    def test_completed_runs_are_never_reported_however_old(self):
        runs = [run(500.0, status="completed")]
        assert bsc.check_run_health(runs, now=NOW) == []

    def test_a_dispatched_run_can_still_be_stuck(self):
        """Run health is about the runner, so the trigger is irrelevant."""
        runs = [run(4.0, event="workflow_dispatch", status="queued")]
        assert bsc.check_run_health(runs, now=NOW) != []


def rerun(created_hours_ago, started_hours_ago, status):
    """A run re-run later: `createdAt` stays the first attempt's, and
    `startedAt` (the API's run_started_at) resets to the latest attempt."""
    r = run(created_hours_ago, status=status)
    r["startedAt"] = (NOW - timedelta(hours=started_hours_ago)).isoformat().replace("+00:00", "Z")
    return r


class TestRunHealthOnARerun:
    """Re-running a failed chain is the documented recovery, and a re-run keeps
    its run's `createdAt`. Ages measured from it called a re-run started minutes
    ago stuck or queued for as long as the first attempt was old."""

    def test_a_rerun_in_progress_for_minutes_is_not_stuck(self):
        runs = [rerun(30.0, 0.5, "in_progress")]
        assert bsc.check_run_health(runs, now=NOW) == []

    def test_a_rerun_queued_for_minutes_is_not_an_offline_runner(self):
        runs = [rerun(30.0, 0.5, "queued")]
        assert bsc.check_run_health(runs, now=NOW) == []

    def test_a_rerun_can_still_be_stuck(self):
        runs = [rerun(30.0, 6.0, "in_progress")]
        problems = bsc.check_run_health(runs, now=NOW)
        assert any("RUNNING for 6.0h" in p for p in problems), problems

    def test_the_watchdog_asks_for_the_attempt_start(self):
        """Without the field in the query the tool can only fall back to
        `createdAt`, and the fix above never reaches the workflow."""
        workflow = (pathlib.Path(__file__).resolve().parents[3]
                    / ".github" / "workflows" / "bench-watchdog.yml").read_text()
        query = next(line for line in workflow.splitlines()
                     if "--json" in line and "databaseId" in line)
        assert "startedAt" in query.split("--json", 1)[1], query


class TestStaleScheduledQuery:
    """One stale answer from the scheduled-only query must not page.

    A watchdog run got a scheduled-only answer whose newest run was 744.9h old
    while scheduled nightlies had run green the two previous days, and filed
    "is the schedule disabled?". The all-events query already in hand showed
    the newer scheduled runs; it is the cross-check.
    """

    STALE = [run(744.9 + i * 24) for i in range(10)]      # a month-old page

    def test_a_stale_answer_is_replaced_by_the_fresh_scheduled_runs(self):
        fresh = [run(20.0), run(44.0), run(2.0, event="push")]
        sched, warnings = bsc.reconcile_scheduled(fresh, self.STALE)
        assert [r["databaseId"] for r in sched] == [run(20.0)["databaseId"],
                                                     run(44.0)["databaseId"]]
        assert len(warnings) == 1 and "looked stale" in warnings[0]

    def test_the_replaced_answer_raises_no_stale_or_gap_problem(self):
        fresh = [run(20.0), run(44.0)]
        sched, _ = bsc.reconcile_scheduled(fresh, self.STALE)
        assert bsc.check_schedule(sched, now=NOW, cron=CRON) == []

    def test_the_lists_are_not_merged_into_a_fake_gap(self):
        """Fresh plus stale would put a ~700h hole between them."""
        fresh = [run(20.0)]
        sched, _ = bsc.reconcile_scheduled(fresh, self.STALE)
        assert len(sched) == 1
        assert bsc.check_schedule(sched, now=NOW, cron=CRON) == []

    def test_an_agreeing_answer_is_used_as_is_with_no_warning(self):
        runs = cadence(24.0)
        sched, warnings = bsc.reconcile_scheduled(runs[:3], runs)
        assert sched == runs and warnings == []

    def test_no_scheduled_run_in_the_all_events_list_changes_nothing(self):
        """A burst of dispatches can push every scheduled run out of it."""
        dispatches = [run(h, event="workflow_dispatch") for h in (1, 2, 3)]
        sched, warnings = bsc.reconcile_scheduled(dispatches, self.STALE)
        assert sched == self.STALE and warnings == []

    def test_a_genuinely_dead_cron_still_alarms(self):
        """Both queries old: nothing fresher to fall back on, so stale fires."""
        sched, warnings = bsc.reconcile_scheduled(self.STALE[:3], self.STALE)
        assert warnings == []
        problems = bsc.check_schedule(sched, now=NOW, cron=CRON)
        assert any("old" in p for p in problems), problems


class TestACrashIsNotReadAsHealthy:
    """bench-watchdog.yml reads exit 1 as "problems found, see problems.txt"
    and anything above 1 as "the check could not run". An uncaught exception
    also exits 1 but writes no problems file, so the step passed green with
    nothing checked."""

    def _run(self, tmp_path, all_runs_text):
        (tmp_path / "runs.json").write_text(all_runs_text)
        (tmp_path / "scheduled.json").write_text("[]")
        return subprocess.run(
            [sys.executable, str(TOOL), "runs.json", "scheduled.json"],
            cwd=tmp_path, capture_output=True, text=True, timeout=30,
        )

    def test_a_run_with_no_timestamp_exits_above_one(self, tmp_path):
        res = self._run(tmp_path, json.dumps([{"event": "schedule"}]))
        assert res.returncode == 2, res.stdout + res.stderr
        assert "no creation timestamp" in res.stderr
        assert not (tmp_path / "problems.txt").exists()

    def test_unparseable_run_history_exits_above_one(self, tmp_path):
        res = self._run(tmp_path, "not json")
        assert res.returncode == 2, res.stdout + res.stderr
