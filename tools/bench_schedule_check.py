#!/usr/bin/env python3
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""
Decide whether the nightly bench schedule is healthy, from its run history.

Split out of bench-watchdog.yml so the decision can be tested. The workflow
keeps the querying and the alerting; this file holds the arithmetic, which is
the part that was wrong.

WHAT WAS WRONG
--------------
The check asked "is the newest scheduled run more than 26h old?", evaluated
whenever the watchdog's own `41 */6` cron happened to fire. Nominal spacing is
24h, so that left two hours of headroom, sampled at four arbitrary offsets a
day -- and GitHub's scheduled-event queue spends it.

WHY LATENESS, NOT SPACING
-------------------------
Spacing looks like the obvious measure and is a poor one. Measured over the ten
scheduled runs to 2026-09-01, spacing barely moves while the schedule visibly
decays:

    interval spread   17.9h .. 33.6h, mean 24.47h   (nominal 24h)
    lateness vs cron  0.4h 0.5h 0.6h 0.6h  then  4.6h 4.8h 4.6h 7.3h 10.2h 10.9h

Spacing self-corrects: a night that lands 7h late shortens the *next* interval,
so a decaying schedule still averages ~24h. Lateness does not -- it is measured
against a fixed declared time and shows the regime change unmistakably, roughly
a 9x margin between healthy and degraded. It also fingers the right night: this
turned on 2026-08-27, four days before anyone noticed.

So spacing is kept only for the unambiguous case (a gap so large a night was
certainly skipped), and lateness carries the degradation signal.

WHAT IS CHECKED
---------------
  stale     The newest scheduled run is older than STALE_ALERT_HOURS. The
            backstop nothing else provides: if the cron is dead, no further run
            ever arrives, so no gap and no lateness sample is ever formed.
  gap       The NEWEST interval between scheduled runs, when it is above
            GAP_ALERT_HOURS. Set well above nominal, because a merely late
            night is lateness, not a miss. Only the newest interval counts;
            see WHY A RECOVERED GAP IS SILENT. GAP_LOOKBACK_HOURS also drops a
            gap whose closing run is itself old, which `stale` reports.
These are PROBLEMS: any one of them exits 1 and files a `bench-alert` issue.

WHAT IS WARNED ABOUT
--------------------
  lateness  Mean delay against the cron declared in nightly-bench.yml, above
            LATENESS_WARN_HOURS. This is the leading indicator: once lateness
            approaches half a day, "late" and "missed" are indistinguishable
            until the run either arrives or does not.

This is a WARNING: it is printed, written to warnings.txt, and carried in the
alert body whenever something else fires -- but it never exits 1 on its own.

WHY LATENESS IS REPORT-ONLY
---------------------------
The delay is GitHub's scheduled-event queue. Nothing in this repository can
bound it, and nightly-bench.yml already says so. A regime change on 2026-08-27
took the mean from ~0.5h to ~4.1h against a 3h threshold, and it has stayed
there.

Left as a problem, that is an issue filed every night, forever, for a condition
that will still be true tomorrow: `bench_alert.sh` searches only for an OPEN
issue, so the recovery job closing one on a green night guarantees the next
watchdog run files another. A `bench-alert` issue that is usually open for the
boring reason is one nobody reads on the night it is open for a real one --
which is the failure this file's own docstring set out to avoid.

Raising the threshold was the other option and is worse: it silences the signal
on exactly the nights it was built to catch, and re-mutes itself as the queue
degrades further. So the measurement is kept and the paging is dropped.

WHY A RECOVERED GAP IS SILENT
-----------------------------
The gap check used to report the largest interval anywhere in the lookback, so
a gap kept alarming for GAP_LOOKBACK_HOURS after it ended. That is the loop
above in another form. One 120.6h gap that ended on 2026-09-15 filed five
issues in two days (#568): a green nightly closed each one, and the next
watchdog run still saw the gap in its window and filed another.

A gap stops being the newest interval as soon as the next scheduled night
runs. From then on the nightly's own notify jobs own the issue: a green night
closes it and a red one files it. So only the newest interval can raise a gap,
and each missed night alarms until the schedule shows it has come back.

The cron is parsed from the workflow rather than duplicated here, so the two
cannot drift.

WHY THE TWO QUERIES ARE CROSS-CHECKED
-------------------------------------
The cadence checks read the scheduled-only query, and they used to trust it
alone. One watchdog run got an answer from it whose newest scheduled run was
744.9h old, while scheduled nightlies had run green the previous two days, and
filed "is the schedule disabled?" -- with the same query returning the right
answer minutes later. One stale read was enough to page.

The all-events query already sits next to it, and it carries the newest runs
of every event, scheduled ones included. So when a scheduled run in the
all-events list is NEWER than anything the scheduled-only query returned, the
scheduled-only answer is stale: cadence is judged from the scheduled runs the
all-events list shows instead, and the stale read is reported as a warning.
The fresh list is used ALONE rather than merged with the stale one, because a
merge would put a fabricated hole between the fresh runs and the stale ones,
which the gap check would then report as a missed night.

WHY EVERY BENCH WORKFLOW, NOT JUST THE NIGHTLY
----------------------------------------------
Everything above reads nightly-bench.yml's history, so it is blind to the other
bench workflows. Bench: Extended was switched to `disabled_manually` and missed
at least three Saturdays with nothing reporting it, because a disabled
workflow produces no run to fail and nothing here looked. Two checks close that:

  disabled  any workflow whose display name starts with BENCH_PREFIX is not
            `active`. The set is read from the workflow files, so a new bench
            workflow is covered without an edit here.
  extended  the newest scheduled Bench: Extended run is older than
            EXTENDED_STALE_ALERT_HOURS: a weekly cron plus a day of headroom,
            since the scheduled-event queue has delayed runs by up to ~11h.

Both are PROBLEMS. A problem about Bench: Extended is routed to its own alert
stream (`bench-alert-extended`), not the nightly's: the nightly's recovery job
closes `bench-alert` on a green night, which would close a still-true Extended
problem and have the next watchdog run file it again -- the loop described in
WHY A RECOVERED GAP IS SILENT.
"""

import json
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS_DIR = os.path.join(REPO_ROOT, ".github", "workflows")
NIGHTLY = os.path.join(WORKFLOWS_DIR, "nightly-bench.yml")

#: Display-name prefix that marks a workflow as driving (or guarding) the bench.
#: The workflows README documents the convention.
BENCH_PREFIX = "Bench:"
#: Repository path of the weekly workflow, as the Actions API reports it.
EXTENDED_PATH = ".github/workflows/bench-extended.yml"

QUEUED_ALERT_HOURS = float(os.environ.get("QUEUED_ALERT_HOURS", "3"))
RUNNING_ALERT_HOURS = float(os.environ.get("RUNNING_ALERT_HOURS", "5"))
STALE_ALERT_HOURS = float(os.environ.get("SCHEDULE_STALE_ALERT_HOURS", "26"))
GAP_ALERT_HOURS = float(os.environ.get("SCHEDULE_GAP_ALERT_HOURS", "36"))
GAP_LOOKBACK_HOURS = float(os.environ.get("SCHEDULE_GAP_LOOKBACK_HOURS", "96"))
LATENESS_WARN_HOURS = float(os.environ.get("SCHEDULE_LATENESS_WARN_HOURS", "3"))
# One week plus a day: the cron is weekly and a scheduled run can land ~11h late.
EXTENDED_STALE_ALERT_HOURS = float(os.environ.get("EXTENDED_STALE_ALERT_HOURS", "192"))

# Healthy nights land within an hour, so a mean over three or more samples is
# already a trend. Below that one queue hiccup would dominate.
MIN_RUNS_FOR_LATENESS = 3

_CRON_RE = re.compile(r'^\s*-\s*cron:\s*["\']?(\S+)\s+(\S+)\s+\S+\s+\S+\s+\S+["\']?',
                      re.MULTILINE)


def cron_hour_minute(path=NIGHTLY):
    """(hour, minute) UTC of the nightly cron, read from the workflow."""
    m = _CRON_RE.search(open(path).read())
    if not m:
        raise ValueError(f"no cron found in {path}")
    minute, hour = m.group(1), m.group(2)
    if not minute.isdigit() or not hour.isdigit():
        raise ValueError(f"cron is not a fixed daily time: {m.group(0).strip()!r}")
    return int(hour), int(minute)


def parse_created(run):
    """`createdAt` (gh run list) or `created_at` (REST) -> aware datetime."""
    raw = run.get("createdAt") or run.get("created_at")
    if not raw:
        raise ValueError(f"run has no creation timestamp: {run!r}")
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def parse_started(run):
    """When the run's LATEST attempt started, for the run-health ages.

    `startedAt` (gh run list) is the API's run_started_at, which resets on a
    re-run; `createdAt` keeps the first attempt's time. Re-running a failed
    chain is the documented recovery, and measured from `createdAt` a re-run
    started minutes ago read as queued or running for as long as the first
    attempt was old. Falls back to `createdAt` when the field is absent.
    """
    raw = run.get("startedAt") or run.get("run_started_at")
    if not raw:
        return parse_created(run)
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def scheduled_runs(runs):
    """Scheduled runs only, newest first, ignoring manual dispatches."""
    return sorted(
        (r for r in runs if r.get("event") == "schedule"),
        key=parse_created,
        reverse=True,
    )


def lateness_hours(when, hour, minute):
    """Hours between the cron instant that should have fired this run and it."""
    fired = when.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if fired > when:
        fired -= timedelta(days=1)
    return (when - fired).total_seconds() / 3600


def intervals_hours(runs_desc):
    """(interval_hours, newer_run_datetime) per consecutive pair."""
    times = [parse_created(r) for r in runs_desc]
    return [
        ((times[i] - times[i + 1]).total_seconds() / 3600, times[i])
        for i in range(len(times) - 1)
    ]


def reconcile_scheduled(all_runs, scheduled):
    """(scheduled runs to judge cadence by, warnings). See WHY THE TWO QUERIES.

    `scheduled` is the server-filtered scheduled-only query; `all_runs` is the
    all-events query. If a scheduled run visible in `all_runs` is newer than
    every run in `scheduled`, the scheduled-only answer is stale and only the
    fresh scheduled runs are used.
    """
    fresh = scheduled_runs(all_runs)
    sched = scheduled_runs(scheduled)
    if not fresh:
        return scheduled, []
    newest_fresh = parse_created(fresh[0])
    if sched and parse_created(sched[0]) >= newest_fresh:
        return scheduled, []
    shown = f"{parse_created(sched[0]):%Y-%m-%d %H:%M} UTC" if sched else "nothing"
    return fresh, [
        f"the scheduled-runs query looked stale: its newest run was {shown}, "
        f"but the all-events query shows a scheduled run at "
        f"{newest_fresh:%Y-%m-%d %H:%M} UTC. Cadence was judged from the "
        f"{len(fresh)} scheduled run(s) the all-events query shows."
    ]


def check_run_health(runs, now=None):
    """Runs stuck queued or running past every plausible budget."""
    now = now or datetime.now(timezone.utc)
    problems = []
    for r in runs:
        age = (now - parse_started(r)).total_seconds() / 3600
        if r.get("status") == "queued" and age > QUEUED_ALERT_HOURS:
            problems.append(
                f"run {r.get('databaseId')} has been QUEUED for {age:.1f}h - "
                f"is the bench runner offline?"
            )
        if r.get("status") == "in_progress" and age > RUNNING_ALERT_HOURS:
            problems.append(
                f"run {r.get('databaseId')} has been RUNNING for {age:.1f}h - "
                f"stuck past every job timeout"
            )
    return problems


def check_schedule(runs, now=None, cron=None):
    """Return a list of human-readable problems. Empty means healthy."""
    now = now or datetime.now(timezone.utc)
    hour, minute = cron if cron else cron_hour_minute()
    problems = []

    sched = scheduled_runs(runs)
    if not sched:
        return [
            f"no scheduled nightly run in the {len(runs)} run(s) examined - "
            f"is the schedule disabled?"
        ]

    newest = parse_created(sched[0])
    newest_age = (now - newest).total_seconds() / 3600
    if newest_age > STALE_ALERT_HOURS:
        problems.append(
            f"newest scheduled nightly is {newest_age:.1f}h old "
            f"(cron is {hour:02d}:{minute:02d} UTC daily) - is the schedule "
            f"disabled?"
        )

    # Only the newest interval: an older gap has been followed by a scheduled
    # night, whose notify jobs now own the issue. See WHY A RECOVERED GAP IS
    # SILENT.
    intervals = intervals_hours(sched)
    if intervals:
        gap, when = intervals[0]
        recent = (now - when).total_seconds() / 3600 <= GAP_LOOKBACK_HOURS
        if recent and gap > GAP_ALERT_HOURS:
            problems.append(
                f"a {gap:.1f}h gap between consecutive scheduled nightlies, "
                f"ending {when:%Y-%m-%d %H:%M} UTC (nominal is 24h) - a night "
                f"did not run"
            )

    return problems


def check_lateness(runs, now=None, cron=None):
    """Return warnings about schedule lateness. Never a problem on its own.

    Separate from :func:`check_schedule` because the response differs, not
    because the signal is weaker. Lateness is the earliest evidence the
    schedule is decaying, and it is worth having in front of whoever reads an
    alert -- "the night is 5h late" is what makes a missed night ambiguous.
    But it is a condition to know about, not an incident to page on, because
    no change here can affect it. See WHY LATENESS IS REPORT-ONLY above.
    """
    hour, minute = cron if cron else cron_hour_minute()
    sched = scheduled_runs(runs)
    if len(sched) < MIN_RUNS_FOR_LATENESS:
        return []

    delays = [lateness_hours(parse_created(r), hour, minute) for r in sched]
    mean_late = sum(delays) / len(delays)
    if mean_late <= LATENESS_WARN_HOURS:
        return []
    return [
        f"scheduled nightlies are starting {mean_late:.1f}h after the "
        f"{hour:02d}:{minute:02d} UTC cron on average over the last "
        f"{len(delays)} run(s), worst {max(delays):.1f}h - the schedule "
        f"is degrading, and at this delay a late night is "
        f"indistinguishable from a missed one"
    ]


_NAME_RE = re.compile(r'^name:\s*["\']?(.*?)["\']?\s*$', re.MULTILINE)


def bench_workflow_paths(workflows_dir=WORKFLOWS_DIR):
    """Repository paths of every workflow whose display name is a bench one."""
    paths = set()
    for fname in sorted(os.listdir(workflows_dir)):
        if not fname.endswith((".yml", ".yaml")):
            continue
        m = _NAME_RE.search(open(os.path.join(workflows_dir, fname)).read())
        if m and m.group(1).startswith(BENCH_PREFIX):
            paths.add(f".github/workflows/{fname}")
    return paths


def check_workflow_states(workflows, expected_paths):
    """[(path, problem)] for each bench workflow that is not `active`.

    `workflows` is the Actions API's workflow list ({path, state, name}). A
    bench workflow missing from it entirely is reported too: that is a file on
    main that GitHub does not know about, which runs as surely never as a
    disabled one.
    """
    by_path = {w.get("path"): w for w in workflows}
    problems = []
    for path in sorted(expected_paths):
        w = by_path.get(path)
        if w is None:
            problems.append((path, f"{path} is not registered with GitHub Actions "
                                   f"at all, so it never runs"))
        elif w.get("state") != "active":
            problems.append((path, f"{w.get('name') or path} ({path}) is "
                                   f"`{w.get('state')}` - it will not run until "
                                   f"re-enabled in the Actions tab"))
    return problems


def check_extended_cadence(runs, now=None):
    """Problems when Bench: Extended has not been scheduled for over a week."""
    now = now or datetime.now(timezone.utc)
    sched = scheduled_runs(runs)
    if not sched:
        return [f"no scheduled Bench: Extended run in the {len(runs)} run(s) "
                f"examined - is its schedule disabled?"]
    age = (now - parse_created(sched[0])).total_seconds() / 3600
    if age > EXTENDED_STALE_ALERT_HOURS:
        return [f"newest scheduled Bench: Extended run is {age / 24:.1f} days old "
                f"(its cron is weekly) - is it disabled, or is its cron dead?"]
    return []


def _write_list(path, items):
    with open(path, "w") as f:
        f.write("\n".join(f"- {item}" for item in items))


def main():
    # Two queries, because they answer different questions. Run health needs
    # recent runs of every event; cadence needs scheduled runs only, filtered
    # server-side so a burst of manual dispatches cannot evict the history the
    # cadence check depends on.
    #
    # The optional second pair feeds the checks on every bench workflow: the
    # Actions workflow list, and Bench: Extended's scheduled runs.
    if len(sys.argv) not in (3, 5):
        print(f"usage: {sys.argv[0]} <all-runs.json> <scheduled-runs.json> "
              f"[<workflows.json> <extended-scheduled-runs.json>]",
              file=sys.stderr)
        return 2

    all_runs = json.loads(open(sys.argv[1]).read())
    scheduled = json.loads(open(sys.argv[2]).read())

    scheduled, warnings = reconcile_scheduled(all_runs, scheduled)
    problems = check_run_health(all_runs) + check_schedule(scheduled)
    warnings += check_lateness(scheduled)

    # Problems about Bench: Extended go to problems-extended.txt, which the
    # workflow files under Extended's own label. See WHY EVERY BENCH WORKFLOW.
    extended_problems = []
    if len(sys.argv) == 5:
        workflows = json.loads(open(sys.argv[3]).read())
        extended_runs = json.loads(open(sys.argv[4]).read())
        for path, item in check_workflow_states(workflows, bench_workflow_paths()):
            (extended_problems if path == EXTENDED_PATH else problems).append(item)
        extended_problems += check_extended_cadence(extended_runs)

    if extended_problems:
        print("EXTENDED PROBLEMS:")
        for item in extended_problems:
            print(f"- {item}")
        _write_list("problems-extended.txt", extended_problems)

    # Written whether or not anything is wrong: the workflow puts this in the
    # run summary every time, and folds it into the alert body when a problem
    # does fire. A trend nobody is paged for still has to be visible somewhere.
    if warnings:
        print("WARNINGS (reported, not alerted):")
        for item in warnings:
            print(f"- {item}")
        _write_list("warnings.txt", warnings)

    if not problems and not extended_problems:
        print("Bench runs are flowing normally.")
        return 0

    if problems:
        print("PROBLEMS:")
        for item in problems:
            print(f"- {item}")
        _write_list("problems.txt", problems)
    return 1


if __name__ == "__main__":
    # bench-watchdog.yml reads exit 1 as "problems found, see problems.txt"
    # and anything above 1 as "the check could not run". An uncaught exception
    # exits 1 and writes no problems file, so a crash passed the step green.
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
