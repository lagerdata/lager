# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.exit_codes

    The CLI's documented process exit codes.

    A script or an AI agent driving ``lager`` should be able to tell *why* a
    command failed from the exit status alone: retrying makes sense for an
    unreachable box, not for a typo in a net name. Every code here is stable
    and documented in ``docs/source/reference/cli/overview.mdx``.

    The numbers stay clear of the codes ``lager`` already passes through
    from elsewhere:

    * 75 -- ``lager lease``: no box could be leased.
    * 124 / 137 -- ``lager python --timeout`` expired (SIGTERM / SIGKILL).
    * 127 -- ``lager lease``: the wrapped command could not be started.
    * 128+N -- a child process died from signal N (130 = Ctrl-C).
    * 255 -- ``lager python``: the box dropped the stream before an exit code.

    Pass-through commands (``python``, ``exec``, ``lease``, ``devenv``) exit
    with their child's own status, which can be any number. The JSON error
    envelope (see :mod:`cli.output`) is what marks a failure as lager's own.
"""

OK = 0
#: A failure with no more specific code below.
FAILURE = 1
#: Bad arguments or options, or no box selected (Click's own usage code).
USAGE = 2
#: The named box, net, instrument, or driver does not exist.
NOT_FOUND = 3
#: The box did not answer: offline, wrong network, or service down.
UNREACHABLE = 4
#: An operation did not finish in the time allowed.
TIMEOUT = 5
#: The box is locked by someone else.
LOCKED = 6
#: The user answered "no" at a confirmation prompt.
DECLINED = 7
#: A confirmation is required, but there is no terminal to ask on. Re-run
#: with ``--yes`` once a human has approved the action.
CONFIRMATION_REQUIRED = 8
#: The box, instrument, or this command does not support the request.
NOT_SUPPORTED = 9
#: ``LAGER_READ_ONLY`` is set and this command is not a read. A human runs
#: it, or unsets the variable.
READ_ONLY = 10
#: The box refused the action on purpose: its bench policy (the net is
#: protected, the action is outside the policy's envelope, or the policy itself
#: is invalid) or the net's safety limits (a ``safety_*`` reason). Do not retry
#: or work around it; a human changes the policy (``lager policy set``) or the
#: limits. A ``lager python`` script exits with it on an uncaught refusal.
POLICY_DENIED = 11
#: The bench failed, not the firmware: an instrument or a debug probe did not
#: do what was asked (it errored, stopped answering, or its service on the
#: box is down). The JSON envelope's ``details`` names the instrument when
#: the box reports it. A ``lager python`` script exits with it when an
#: uncaught instrument or probe error ends the script.
BENCH_FAULT = 12

#: Stable machine-readable names, used as ``error.code`` in the JSON envelope.
NAMES = {
    FAILURE: 'failure',
    USAGE: 'usage',
    NOT_FOUND: 'not_found',
    UNREACHABLE: 'unreachable',
    TIMEOUT: 'timeout',
    LOCKED: 'locked',
    DECLINED: 'declined',
    CONFIRMATION_REQUIRED: 'confirmation_required',
    NOT_SUPPORTED: 'not_supported',
    READ_ONLY: 'read_only',
    POLICY_DENIED: 'policy_denied',
    BENCH_FAULT: 'bench_fault',
}


def name_for(exit_code):
    """The envelope ``code`` string for an exit status (``'failure'`` if unknown)."""
    return NAMES.get(exit_code, 'failure')
