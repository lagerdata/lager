# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager install`'s progress view of setup_and_deploy_box.sh.

Without --verbose, install shows the same progress bar `lager update` shows,
and the deploy script's full output goes to a log file instead of the
terminal. The view is driven by what the script already prints:

  * ``[N/M] Title`` starts a step (one bar step each);
  * ``Post-Deployment Verification`` starts the last one;
  * ``[WARN] text`` is shown under the bar as it happens, as a warning;
  * ``[NOTE] text`` is shown the same way, as plain text;
  * ``[ERROR] text`` is kept for the failure report.

Two things must still reach the terminal while the bar hides the rest:

  * A prompt on the output stream: the sudo session runs through ``ssh -t``,
    so the box's ``[sudo] password for ...:`` arrives here as a line with no
    newline yet. A partial line that looks like a prompt is shown, and the
    rest of that line (the newline after the password) follows it.
  * A prompt ssh writes to the terminal itself (the box password while the
    key is copied). The script marks that section with ``@@lager:interactive``
    lines, printed only when LAGER_DEPLOY_PROGRESS=1; the bar stops redrawing
    inside it so the prompt is not drawn over.
"""

import codecs
import os
import re
import select
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import click

# Set by install for a quiet run; the script prints its markers only then.
PROGRESS_ENV = 'LAGER_DEPLOY_PROGRESS'
INTERACTIVE_BEGIN = '@@lager:interactive-begin'
INTERACTIVE_END = '@@lager:interactive-end'

LOG_DIR = Path.home() / '.lager_cache' / 'logs'
# Install logs kept; the oldest beyond this are removed when a new one starts.
LOG_KEEP = 20

_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
_STEP_RE = re.compile(r'^\[(\d+)/(\d+)\]\s+(.+)$')
# The end of a partial line that waits for the user: a password or
# passphrase prompt, or a yes/no question.
_PROMPT_RE = re.compile(r'(?:password|passphrase)[^\n]*:\s*$|\(yes/no[^)]*\)\?\s*$', re.IGNORECASE)

# The bar's label for each step title the script prints. A title not here is
# shown as printed, so a new step needs no change on this side to appear.
STEP_LABELS = {
    'Checking SSH Access': 'Checking SSH access...',
    'Configuring Passwordless Sudo': 'Configuring sudo...',
    'Configuring Docker DNS': 'Configuring Docker DNS...',
    'Configuring Box Firewall': 'Configuring firewall...',
    'Deploying Box Code': 'Deploying box code...',
    'Installing J-Link (Optional)': 'Checking J-Link...',
    'Checking the PicoTech SDK (Optional)': 'Checking PicoTech SDK...',
    'Installing Lager CLI on Box Host': 'Installing host CLI...',
    'Starting Docker Containers': 'Starting the box...',
}
VERIFY_TITLE = 'Post-Deployment Verification'
VERIFY_LABEL = 'Verifying...'

# The script's TOTAL_STEPS. Its own `[N/M]` lines carry this M; the scripts
# it runs on the box (start_box.sh's `[1/1]`, the restart-policy check's
# `[1/2]`) print the same shape with their own M, and are not steps here.
SCRIPT_STEPS = len(STEP_LABELS)
# Script steps plus verification. install adds its own steps after these.
DEPLOY_STEPS = SCRIPT_STEPS + 1

# Lines inside "Starting the box" that say what it is waiting on.
_START_DETAILS = (
    ('Pulling the pre-built image', 'pulling image'),
    ('Building Lager Box container', 'building image'),
    ('Oscilloscope daemon is out of date', 'scope daemon'),
    ('Oscilloscope daemon not built yet', 'scope daemon'),
    ('Stopping and removing lager containers', 'restarting'),
    ('Starting containers', 'restarting'),
)


def strip_ansi(text):
    return _ANSI_RE.sub('', text)


def new_log_path(label, now=None):
    """A fresh log path for this install, after pruning old ones."""
    stamp = (now or datetime.now()).strftime('%Y%m%d-%H%M%S')
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', label or 'box')
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        old = sorted(LOG_DIR.glob('install-*.log'), key=lambda p: p.stat().st_mtime)
        for p in old[:max(0, len(old) - (LOG_KEEP - 1))]:
            p.unlink()
    except OSError:
        pass
    return LOG_DIR / f'install-{safe}-{stamp}.log'


def display_path(path):
    """The log path as the user would type it: ~ for the home directory."""
    try:
        return '~/' + str(Path(path).relative_to(Path.home()))
    except ValueError:
        return str(path)


class DeployView:
    """Feeds the deploy script's output to a ProgressBar and a log file."""

    def __init__(self, progress, log, out=None, build_summary=None):
        self.progress = progress
        self.log = log
        self.out = out or sys.stdout
        self.build_summary = build_summary
        self.warnings = []
        self.errors = []
        self.tail = []
        self.label = ''
        self.in_start_step = False
        self.interactive = False
        self.prompt_open = False
        self._buf = ''

    # -- terminal helpers ------------------------------------------------

    def _write(self, text):
        self.out.write(text)
        self.out.flush()

    def _show_line(self, text, fg=None):
        """Print one line above the bar, then let the bar redraw.

        Ends in CR LF, not LF: while `ssh -t` waits for a sudo password the
        terminal is in raw mode, where a bare LF moves down without returning
        to the first column."""
        self.progress.pause()
        if fg and getattr(self.out, 'isatty', lambda: False)():
            text = click.style(text, fg=fg)
        self._write(text + '\r\n')
        if not self.interactive and not self.prompt_open:
            self.progress.resume()

    # -- input -----------------------------------------------------------

    def feed(self, text):
        """Take a chunk of output, as read; lines may be split anywhere."""
        if not text:
            return
        self.log.write(strip_ansi(text).replace('\r\n', '\n'))
        self.log.flush()
        self._buf += text
        while '\n' in self._buf:
            line, self._buf = self._buf.split('\n', 1)
            if self.prompt_open:
                # The rest of the prompt's line: the newline after the
                # password. Then the bar comes back.
                self._write(strip_ansi(line).replace('\r', '') + '\n')
                self.prompt_open = False
                if not self.interactive:
                    self.progress.resume()
                continue
            self._line(line)
        if self._buf:
            self._partial()

    def finish(self):
        if self._buf:
            self._line(self._buf)
            self._buf = ''
        if self.prompt_open:
            self._write('\n')
            self.prompt_open = False

    def _partial(self):
        if self.prompt_open:
            self._write(strip_ansi(self._buf))
            self._buf = ''
            return
        visible = strip_ansi(self._buf).split('\r')[-1]
        if _PROMPT_RE.search(visible):
            self.progress.pause()
            if self.label:
                # CR LF for the same reason as _show_line: ssh -t has the
                # terminal in raw mode by the time its prompt arrives.
                self._write(self.label.rstrip('.') + '\r\n')
            self._write(visible.lstrip())
            self.prompt_open = True
            self._buf = ''

    def _line(self, raw):
        # A carriage return inside a line redraws it: keep the last drawing.
        text = strip_ansi(raw).rstrip('\r').split('\r')[-1].strip()
        if not text:
            return
        self.tail.append(text)
        if len(self.tail) > 40:
            del self.tail[0]

        if text == INTERACTIVE_BEGIN:
            self.interactive = True
            self.progress.pause()
            return
        if text == INTERACTIVE_END:
            self.interactive = False
            self.progress.resume()
            return

        step = _STEP_RE.match(text)
        if step and int(step.group(2)) == SCRIPT_STEPS:
            title = step.group(3).strip()
            self.label = STEP_LABELS.get(title, title)
            self.in_start_step = title == 'Starting Docker Containers'
            self.progress.update(self.label)
            return
        if text == VERIFY_TITLE:
            self.label = VERIFY_LABEL
            self.in_start_step = False
            self.progress.update(self.label)
            return

        if text.startswith('[WARN]'):
            message = text[len('[WARN]'):].strip()
            self.warnings.append(message)
            self._show_line(f'  Warning: {message}', fg='yellow')
            return
        if text.startswith('[NOTE]'):
            # Something to read, not a problem (a licence the install accepts).
            self._show_line(f'  {text[len("[NOTE]"):].strip()}')
            return
        if text.startswith('[ERROR]'):
            self.errors.append(text[len('[ERROR]'):].strip())
            return

        if self.in_start_step:
            for needle, detail in _START_DETAILS:
                if needle in text:
                    self.progress.set_detail(detail)
                    return
            if self.build_summary:
                summary = self.build_summary(text)
                if summary and text.startswith('#'):
                    self.progress.set_detail(summary)


def run_quietly(args, *, env, timeout, view):
    """Run the deploy script with its output fed to ``view``.

    Returns the exit code. Raises subprocess.TimeoutExpired after killing the
    script when ``timeout`` (seconds; None or 0 for none) runs out.
    """
    env = dict(env or os.environ)
    env[PROGRESS_ENV] = '1'
    proc = subprocess.Popen(
        args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=None, bufsize=0,
    )
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while True:
            wait = 1.0
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    proc.kill()
                    proc.wait()
                    raise subprocess.TimeoutExpired(args, timeout)
                wait = min(wait, left)
            ready, _, _ = select.select([fd], [], [], wait)
            if not ready:
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            view.feed(decoder.decode(chunk))
        view.feed(decoder.decode(b'', final=True))
        view.finish()
        return proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
