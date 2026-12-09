#!/usr/bin/env bash
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
#
# Upsert the single bench-alert issue. Shared by the notify jobs in
# nightly-bench.yml and by bench-watchdog.yml so every bench problem lands in
# ONE open issue instead of a new issue per red night -- the 2026-08 nightly
# outage ran eight consecutive nights precisely because nothing filed anything.
#
#   bench_alert.sh alert   "<title>" <body-file>   comment on the open
#                                                  bench-alert issue, or
#                                                  create (and pin) it
#   bench_alert.sh recover <body-file>             comment on and close the
#                                                  open issue; no-op when
#                                                  none is open
#
# The body is a FILE, not a string, so callers can build multi-line markdown
# without fighting shell quoting (a heredoc inside `$()` with an apostrophe
# in it does not even parse under bash 3.2, which is what macOS ships).
#
# Requires: gh on PATH, GH_TOKEN with issues:write, GH_REPO set. The label
# must already exist in the repo -- issue creation fails on an unknown label,
# and that failure is deliberate: a missing label means the alerting setup is
# broken, which should be loud, not papered over.
#
# BENCH_ALERT_LABEL selects which issue stream to write (default
# `bench-alert`). This is the ONLY thing that separates two streams: dedupe,
# reuse and recover all key on the label, never on the title, so two callers
# passing different titles under one label still share one issue -- and
# whichever fired first names it. `bench-extended.yml` sets
# `bench-alert-extended` for exactly that reason. A `recover` closes only the
# label it was invoked with, so a stream with no recovery caller (Extended) is
# closed by hand, and the nightly's recovery cannot close it by accident.
#
# Pinning is best-effort: it needs more than issues:write, so it is allowed
# to fail without failing the alert itself. Issues are unpinned before being
# closed -- GitHub keeps a closed issue pinned, and pins cap at 3 per repo,
# so leaked pins would eventually break pinning entirely.
#
# GitHub's issue LIST endpoints -- search-backed `gh issue list` AND the
# REST issues endpoint -- are eventually consistent: measured live, an issue
# created 1-2s earlier is invisible to both, and each mechanism filed a
# duplicate during validation. No read-side query beats that, so the guards
# are temporal and structural instead:
#   - alert re-checks once after a grace sleep before creating, which covers
#     the observed seconds-scale lag window;
#   - recover closes EVERY open bench-alert issue it can see, in two passes
#     with the same grace sleep between them, so any duplicate that still
#     slips through heals on the next green night instead of accumulating.
# In production the writers (nightly notify, 6-hourly watchdog) are minutes
# to hours apart, far outside the lag window; the sleeps only ever cost the
# create path a few seconds.

set -euo pipefail

LABEL="${BENCH_ALERT_LABEL:-bench-alert}"
# Labels applied ALONGSIDE $LABEL when this script files a new issue. Every
# auto-filed bench alert is CI work by construction -- the fix lands in a
# workflow, on the runner box, or in the bench fixture -- so it should carry
# the CI label without anyone remembering to add it.
#
# It has to happen at CREATION. These issues are closed by the recovery job and
# a fresh one is opened by the next failure, so a label added by hand lives
# exactly until the next green night. Dedupe, reuse and recover all key on
# $LABEL alone, so extra labels cannot affect which issue is found or closed.
# Set to empty to file with $LABEL only -- note `-` rather than `:-`, so an
# explicitly empty value means "no extra labels" instead of falling back to
# the default the way an unset one does.
EXTRA_LABELS="${BENCH_ALERT_EXTRA_LABELS-CI}"
# Grace window for list-after-write consistency. Measured lag is 1-5s; 10s
# gives margin without meaningfully slowing an alert.
RECHECK_SECONDS="${BENCH_ALERT_RECHECK_SECONDS:-10}"

usage() {
    echo "usage: $0 alert <title> <body-file> | $0 recover <body-file>" >&2
    exit 2
}

[ $# -ge 1 ] || usage
mode=$1
shift

open_issues() {
    # REST, not `gh issue list` -- see header. The issues endpoint returns
    # pull requests too (they are issues underneath); filter them out.
    gh api "repos/${GH_REPO}/issues?labels=${LABEL}&state=open&per_page=20" \
        --jq '.[] | select(.pull_request | not) | .number'
}

pin_mutation() {
    # $1 = pinIssue | unpinIssue, $2 = issue number. Best-effort by contract:
    # pinning needs more than issues:write on some token shapes.
    node_id=$(gh api "repos/${GH_REPO}/issues/$2" --jq .node_id)
    gh api graphql \
        -f query="mutation(\$id: ID!) { $1(input: {issueId: \$id}) { issue { number } } }" \
        -f id="$node_id" >/dev/null 2>&1
}

case "$mode" in
    alert)
        [ $# -eq 2 ] || usage
        title=$1
        body_file=$2
        [ -f "$body_file" ] || { echo "no such body file: $body_file" >&2; exit 2; }
        # The whole list, then its first line -- never `open_issues | head -1`.
        # head exits after one line, and a gh still writing the next number
        # dies of SIGPIPE; under pipefail that fails the assignment and
        # `set -e` aborts before any alert is filed. Two or more open issues
        # is exactly the duplicate case this script has to absorb.
        numbers=$(open_issues)
        existing=${numbers%%$'\n'*}
        if [ -z "$existing" ]; then
            # An empty read may be lag, not absence: a writer that created
            # the issue seconds ago is invisible to the list endpoints for a
            # few seconds (see header). Re-check once before creating.
            sleep "$RECHECK_SECONDS"
            numbers=$(open_issues)
            existing=${numbers%%$'\n'*}
        fi
        if [ -n "$existing" ]; then
            gh issue comment "$existing" --repo "$GH_REPO" --body-file "$body_file"
            echo "commented on open ${LABEL} issue #${existing}"
        else
            create_args=(--repo "$GH_REPO" --title "$title"
                         --body-file "$body_file" --label "$LABEL")
            # An array, so an empty EXTRA_LABELS omits the flag entirely
            # rather than passing --label "", which errors.
            if [ -n "$EXTRA_LABELS" ]; then
                create_args+=(--label "$EXTRA_LABELS")
            fi
            url=$(gh issue create "${create_args[@]}")
            echo "created ${url}"
            number=${url##*/}
            pin_mutation pinIssue "$number" \
                && echo "pinned #${number}" \
                || echo "could not pin #${number} (non-fatal)"
        fi
        ;;
    recover)
        [ $# -eq 1 ] || usage
        body_file=$1
        [ -f "$body_file" ] || { echo "no such body file: $body_file" >&2; exit 2; }
        # Two passes with a grace sleep between them: a just-created
        # duplicate can be invisible to the first read (see header).
        closed_any=""
        for pass in 1 2; do
            numbers=$(open_issues)
            for number in $numbers; do
                gh issue comment "$number" --repo "$GH_REPO" --body-file "$body_file"
                pin_mutation unpinIssue "$number" || true
                gh issue close "$number" --repo "$GH_REPO"
                echo "closed ${LABEL} issue #${number}"
                closed_any=1
            done
            if [ "$pass" -eq 1 ]; then
                sleep "$RECHECK_SECONDS"
            fi
        done
        if [ -z "$closed_any" ]; then
            echo "no open ${LABEL} issue; nothing to close"
        fi
        ;;
    *)
        usage
        ;;
esac
