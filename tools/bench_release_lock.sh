#!/bin/bash
# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
#
# Release a bench box lock left by a run of this repository, and say so when
# it cannot.
#
# The bench workflows used to release with
#
#     lager boxes unlock --box "$LAGER_BOX" --force 2>/dev/null || true
#
# When the box's lager service was down, that unlock failed, `2>/dev/null`
# discarded the error and `|| true` passed the step. The lock is stored on the
# box, so it came back with the service and blocked the run's own re-run, with
# nothing in the first run saying it was still held (#639).
#
# This helper asks the box who holds the lock, releases it only when a run of
# this repository holds it, and confirms the release. A box that does not
# answer is asked again until the attempts run out. A lock still held at the
# end is a `::warning` naming the holder and the command that clears it.
#
# Only a lock held by a run of THIS repository is released, the same rule as
# the "Release a box lock left by a dead CI run" step at the start of every
# bench job. A lock a person took to work on the bench is reported and left
# alone. Every bench workflow shares one non-cancelling concurrency group, so a
# run-held lock found here belongs to this run or to a dead one.
#
# The exit status is 0 by default. A failed release must be reported, never
# fail a cleanup step or end the recovery script it runs inside.
#
# BENCH_LOCK_STRICT=1 is for the LAST step of a bench job, after every other
# step that talks to the box: there, a lock this run still holds will block the
# next run, so it is an error and the exit status is 1. As a warning it rode
# along on green runs that left the bench locked (#661). Someone else's lock is
# still only a notice in strict mode.
#
# Usage: bench_release_lock.sh <box> [<attempts>] [<interval-seconds>]
#
#   box       the box name, as `lager boxes` lists it
#   attempts  how many times to ask the box (default 6)
#   interval  seconds between attempts while the box does not answer (default 5)
#
# LAGER_BIN overrides the lager command, for the unit tests only.
#
# The probe runs as a holder that is not this run (#661). `lager hello` names a
# lock only when it belongs to someone else: a lock held under the caller's own
# CI identity counts as the caller's, and `hello` says nothing about it. That
# identity comes from GITHUB_RUN_ID and the job, so in the cleanup step of the
# run that took the lock, a plain `hello` reported "no lock" and the lock stayed
# until the next run. LAGER_LOCK_HOLDER replaces that identity for the probe
# only; `hello` takes no lock, and the unlock below is unaffected.

set -u

box="${1:?usage: bench_release_lock.sh <box> [<attempts>] [<interval-seconds>]}"
attempts="${2:-6}"
interval="${3:-5}"
lager_bin="${LAGER_BIN:-lager}"
repo="${GITHUB_REPOSITORY:-}"
strict="${BENCH_LOCK_STRICT:-0}"

ours_prefix="is locked by github ${repo} run "
released=""
holder=""
answered=0
probe_holder="bench-release-lock-probe"

probe() {
    LAGER_LOCK_HOLDER="$probe_holder" "$lager_bin" hello --box "$box" 2>&1
}

for ((i = 1; i <= attempts; i++)); do
    if out=$(probe); then
        answered=1
        holder=$(printf '%s\n' "$out" | grep -o "is locked by [^;]*" | head -1 | sed 's/^is locked by //')
        if [ -z "$holder" ]; then
            if [ -n "$released" ]; then
                echo "Released the box lock on ${box} held by ${released}."
            else
                echo "No box lock held on ${box}."
            fi
            exit 0
        fi
        if [ -z "$repo" ] || ! printf '%s\n' "$out" | grep -qF "$ours_prefix"; then
            echo "::notice title=Box lock held by someone else::Box ${box} is locked by ${holder}. It is not a run of this repository, so it was left in place."
            exit 0
        fi
        # Our lock is still there, so an earlier release did not take.
        released=""
        if "$lager_bin" boxes unlock --box "$box" --force >/dev/null 2>&1; then
            released="$holder"
            # Confirm on the next pass, without waiting.
            continue
        fi
    fi
    if [ "$i" -lt "$attempts" ]; then
        sleep "$interval"
    fi
done

# A release no probe has confirmed yet: an unlock on the last attempt, or one
# the box stopped answering after. Read the answer as the loop does: someone
# else's lock is theirs to keep, and a box that does not answer has not shown
# that the lock is still held.
unconfirmed=0
if [ -n "$released" ]; then
    if out=$(probe); then
        holder=$(printf '%s\n' "$out" | grep -o "is locked by [^;]*" | head -1 | sed 's/^is locked by //')
        if [ -z "$holder" ]; then
            echo "Released the box lock on ${box} held by ${released}."
            exit 0
        fi
        if ! printf '%s\n' "$out" | grep -qF "$ours_prefix"; then
            echo "::notice title=Box lock held by someone else::Box ${box} is locked by ${holder}. It is not a run of this repository, so it was left in place."
            exit 0
        fi
    else
        unconfirmed=1
    fi
fi

level="warning"
if [ "$strict" = "1" ]; then
    level="error"
fi
if [ "$answered" -eq 0 ]; then
    echo "::${level} title=Box lock state unknown::Box ${box} did not answer after ${attempts} attempts, so a lock this run took can still be held. Once the box is back: lager boxes unlock --box ${box} --force"
elif [ "$unconfirmed" -eq 1 ]; then
    echo "::${level} title=Box lock release unconfirmed::Box ${box} accepted the release of the lock held by ${released}, then stopped answering, so the lock can still be held. Once the box is back: lager boxes unlock --box ${box} --force"
else
    echo "::${level} title=Box lock still held::Box ${box} is still locked by ${holder} after ${attempts} attempts. It blocks the next run, including a re-run of this one. To clear it: lager boxes unlock --box ${box} --force"
fi
[ "$strict" = "1" ] && exit 1
exit 0
