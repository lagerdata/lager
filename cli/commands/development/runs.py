# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""
    lager.commands.development.runs

    ``lager runs``: the run records a box keeps, after the run.

    Every ``lager python`` run leaves a final record on the box
    (docs/reference/run-record.md), whether or not the client saved a copy.
    ``list`` pages through them newest first, ``show`` prints one, and
    ``download`` brings one back with its output files, as ``lager python
    --download`` does at the end of a run. All three only read the box.
"""

import os

import click
import requests

from ... import exit_codes
from ... import run_record as _run_record
from ...core.group_usage import LagerGroup
from ...output import emit, json_flag_default, wants_json


def _error(problem, *, cause=None, fixes=None, exit_code=exit_codes.FAILURE):
    from ...errors import LagerError
    return LagerError(problem, cause=cause, fixes=fixes, exit_code=exit_code)


def _session(ctx, box):
    from ...box_storage import resolve_and_validate_box_with_name
    box_ip, box_name = resolve_and_validate_box_with_name(ctx, box, read_only=True)
    display = box_name or box_ip
    return ctx.obj.get_session_for_box(box_ip, box_name=box_name), box_ip, display


def _call(display, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        from ...errors import connection_error
        raise connection_error(exc, host=display)


def _json(resp, display, what):
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise _error(f'{display} sent something that is not a JSON object for {what}.')
    return body


def _record(session, box_ip, display, run_id):
    """The box's final record of ``run_id``; raises when it has none."""
    resp = _call(display, session.get_run_record, box_ip, run_id)
    if resp.status_code == 404:
        raise _error(f'{display} has no run record {run_id}.',
                     cause='The run ID is wrong, or the box pruned the record: it keeps '
                           'its most recent runs only.',
                     fixes=[f'List the runs it keeps: lager runs list --box {display}'],
                     exit_code=exit_codes.NOT_FOUND)
    if resp.status_code == 202:
        raise _error(f'Run {run_id} is still running or finishing on {display}.',
                     fixes=['Run the command again when the run has ended.'])
    if resp.status_code != 200:
        raise _error(f'{display} answered GET /run-records/{run_id} with HTTP {resp.status_code}.')
    return _json(resp, display, f'run {run_id}')


def _summary_line(entry):
    exit_ = entry.get('exit') or {}
    code = exit_.get('code')
    results = entry.get('resultsSummary') or {}
    tests = ''
    if results:
        tests = (f"{results.get('passed', 0)}/{results.get('total', 0)} passed"
                 + (f", {results['failed']} failed" if results.get('failed') else '')
                 + (f", {results['error']} error" if results.get('error') else ''))
    return [
        str(entry.get('boxSequence', '')),
        entry.get('runId') or '',
        entry.get('startedAt') or '',
        '' if code is None else str(code),
        exit_.get('reason') or '',
        entry.get('entrypoint') or '',
        tests,
    ]


@click.group(cls=LagerGroup, invoke_without_command=True)
@click.pass_context
def runs(ctx):
    """
        List, show and download the run records a box keeps
    """
    if ctx.invoked_subcommand is None:
        from ...output import echo_group_help
        echo_group_help(ctx)


@runs.command('list')
@click.pass_context
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--limit', type=click.IntRange(1, 500), default=20, show_default=True,
              help='How many runs to list')
@click.option('--before', type=click.IntRange(min=0), default=None,
              help='Only runs older than this box sequence number (the "next" of a previous page)')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def list_(ctx, box, limit, before, as_json):
    """List the box's run records, newest first"""
    as_json = wants_json(as_json)
    session, box_ip, display = _session(ctx, box)
    resp = _call(display, session.list_run_records, box_ip, limit=limit, before=before)
    if resp.status_code == 404:
        raise _error(f'{display} cannot list its run records.',
                     cause='The box runs a lager version from before `lager runs`.',
                     fixes=[f'Update the box: lager update --box {display}'],
                     exit_code=exit_codes.NOT_SUPPORTED)
    if resp.status_code != 200:
        raise _error(f'{display} answered GET /run-records with HTTP {resp.status_code}.')
    body = _json(resp, display, 'the run list')
    records = body.get('records') if isinstance(body.get('records'), list) else []
    data = {'box': display, 'records': records, 'next': body.get('next'),
            'keep': body.get('keep')}

    def human(_data):
        if not records:
            click.echo(f'{display} has no run records.')
            return
        from texttable import Texttable
        table = Texttable(max_width=0)
        table.set_deco(Texttable.HEADER)
        table.header(['SEQ', 'RUN ID', 'STARTED', 'EXIT', 'REASON', 'ENTRYPOINT', 'TESTS'])
        for entry in records:
            if isinstance(entry, dict):
                table.add_row(_summary_line(entry))
        click.echo(table.draw())
        if data['next'] is not None:
            click.echo(f'More: lager runs list --box {display} --before {data["next"]}')

    emit(data, human, local_json=as_json)


@runs.command('show')
@click.pass_context
@click.argument('run_id')
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the whole run record as one JSON object.')
def show(ctx, run_id, box, as_json):
    """Show one run record: how the run ended, its tests and its outputs"""
    as_json = wants_json(as_json)
    session, box_ip, display = _session(ctx, box)
    record = _record(session, box_ip, display, run_id)

    def human(rec):
        exit_ = rec.get('exit') or {}
        code = rec.get('code') or {}
        click.echo(f"Run {rec.get('runId')} on {display} (sequence {rec.get('boxSequence')})")
        click.echo(f"  Started:  {rec.get('startedAt')}")
        click.echo(f"  Finished: {rec.get('finishedAt')}")
        click.echo(f"  Exit:     {exit_.get('code')} ({exit_.get('reason')})")
        click.echo(f"  Code:     {code.get('entrypoint')}"
                   + (f" (runner {code['runner']})" if code.get('runner') else ''))
        firmware = (rec.get('dutState') or {}).get('firmware') or []
        for image in firmware:
            if isinstance(image, dict):
                click.echo(f"  Firmware: {image.get('net')}: {image.get('state')} "
                           f"{image.get('fileName') or ''} {(image.get('sha256') or '')[:12]}".rstrip())
        summary = rec.get('resultsSummary')
        if summary:
            click.echo(f"  Tests:    {summary.get('passed', 0)} passed, {summary.get('failed', 0)} failed, "
                       f"{summary.get('error', 0)} error, {summary.get('skipped', 0)} skipped "
                       f"of {summary.get('total', 0)}")
            for result in rec.get('results') or []:
                if not isinstance(result, dict):
                    continue
                kind = f" [{result['errorKind']}]" if result.get('errorKind') else ''
                click.echo(f"    {result.get('outcome', ''):8} {result.get('nodeid')}{kind}")
                if result.get('outcome') in ('failed', 'error') and result.get('message'):
                    click.echo(f"             {str(result['message']).splitlines()[-1][:200]}")
        outputs = [o for o in rec.get('outputs') or [] if isinstance(o, dict)]
        if outputs:
            click.echo(f'  Outputs:  {len(outputs)} file(s); '
                       f'lager runs download {rec.get("runId")} --box {display}')

    emit(record, human, local_json=as_json)


@runs.command('download')
@click.pass_context
@click.argument('run_id')
@click.option('--box', required=False, help='Lager Box name or IP')
@click.option('--dest', type=click.Path(file_okay=False), default='.', show_default=True,
              help='Folder to create the run folder in')
@click.option('--json', 'as_json', is_flag=True, default=json_flag_default,
              help='Print the result as one JSON object.')
def download(ctx, run_id, box, dest, as_json):
    """Download a run's record and output files into a folder named after the run"""
    as_json = wants_json(as_json)
    session, box_ip, display = _session(ctx, box)
    record = _record(session, box_ip, display, run_id)
    folder = os.path.join(dest, _run_record.run_folder(record, run_id))
    downloaded, missing = _run_record.download_outputs(session, box_ip, record, folder)
    saved = _run_record.save(record, folder)
    if saved is None:
        raise _error(f'Could not write the run record into {folder}.')
    problems = _run_record.check(record, None, downloaded)
    for problem in problems:
        click.secho(f'Run record: {problem}', fg='yellow', err=True)
    data = {'run_id': record.get('runId') or run_id, 'folder': folder, 'record': saved,
            'downloaded': sorted(downloaded.values()), 'missing': missing,
            'problems': problems}

    def human(_data):
        click.echo(f'{len(downloaded)} file(s) and the record in {folder}')
        if missing:
            click.echo(f'{len(missing)} file(s) the record lists are no longer on the box: '
                       'it keeps the output files of its most recent runs only.')

    emit(data, human, local_json=as_json)
