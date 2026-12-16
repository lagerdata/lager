# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""`lager install` without --verbose: a progress bar over the deploy script.

The view reads what setup_and_deploy_box.sh already prints, so these tests
pin both sides: the step titles and markers the script prints, and what the
view does with each kind of line -- including a password prompt that arrives
as a line with no newline, which must reach the terminal.
"""

import io
import pathlib
import re
import subprocess
import sys

import pytest

from cli.commands.utility import _deploy_view
from cli.commands.utility._deploy_view import DeployView, run_quietly

ROOT = pathlib.Path(__file__).resolve().parents[3]
DEPLOY_SCRIPT = ROOT / "cli" / "deployment" / "scripts" / "setup_and_deploy_box.sh"
INSTALL_PY = ROOT / "cli" / "commands" / "utility" / "install.py"


class FakeProgress:
    def __init__(self):
        self.calls = []

    def update(self, label):
        self.calls.append(("update", label))

    def set_detail(self, detail):
        self.calls.append(("detail", detail))

    def pause(self):
        self.calls.append(("pause",))

    def resume(self):
        self.calls.append(("resume",))

    def labels(self):
        return [c[1] for c in self.calls if c[0] == "update"]


def make_view(**kw):
    progress, log, out = FakeProgress(), io.StringIO(), io.StringIO()
    view = DeployView(progress, log, out=out, **kw)
    return view, progress, log, out


class TestTheScriptAndTheViewAgree:
    def test_every_step_the_script_prints_has_a_label(self):
        script = DEPLOY_SCRIPT.read_text()
        titles = re.findall(r'^print_step "([^"]+)"', script, re.M)
        assert titles, "no print_step calls found"
        assert set(titles) == set(_deploy_view.STEP_LABELS)

    def test_the_step_count_matches_the_steps(self):
        script = DEPLOY_SCRIPT.read_text()
        titles = re.findall(r'^print_step "', script, re.M)
        total = int(re.search(r'^TOTAL_STEPS=(\d+)$', script, re.M).group(1))
        # An install once printed "[9/8]".
        assert total == len(titles) == _deploy_view.SCRIPT_STEPS
        assert _deploy_view.DEPLOY_STEPS == total + 1  # plus verification

    def test_verification_title_is_the_one_the_script_prints(self):
        assert f'Post-Deployment Verification' in DEPLOY_SCRIPT.read_text()
        assert _deploy_view.VERIFY_TITLE == 'Post-Deployment Verification'

    def test_the_markers_are_printed_only_for_the_progress_view(self):
        script = DEPLOY_SCRIPT.read_text()
        for name, marker in (("interactive_begin", _deploy_view.INTERACTIVE_BEGIN),
                             ("interactive_end", _deploy_view.INTERACTIVE_END)):
            body = script[script.index(f"{name}() {{"):]
            body = body[:body.index("\n}")]
            assert f'"${{{_deploy_view.PROGRESS_ENV}:-}}" = "1"' in body
            assert f'echo "{marker}"' in body

    def test_markers_wrap_the_key_copy(self):
        script = DEPLOY_SCRIPT.read_text()
        begin = script.index("    interactive_begin\n")
        end = script.index("    interactive_end\n")
        assert begin < script.index('cat "$KEY_FILE.pub" | ssh') < end

    def test_markers_are_silent_without_the_env(self):
        script = DEPLOY_SCRIPT.read_text()
        funcs = ""
        for name in ("interactive_begin", "interactive_end"):
            start = script.index(f"{name}() {{")
            funcs += script[start:script.index("\n}", start) + 2] + "\n"
        run = lambda env: subprocess.run(
            ["bash", "-c", funcs + "interactive_begin; interactive_end"],
            capture_output=True, text=True, env=env).stdout
        assert run({"PATH": "/usr/bin:/bin"}) == ""
        assert run({"PATH": "/usr/bin:/bin", _deploy_view.PROGRESS_ENV: "1"}).split() == [
            _deploy_view.INTERACTIVE_BEGIN, _deploy_view.INTERACTIVE_END]


class TestTheView:
    def test_steps_advance_the_bar_with_short_labels(self):
        view, progress, _, _ = make_view()
        view.feed("\n\x1b[1m\x1b[34m[1/9] Checking SSH Access\x1b[0m\n")
        view.feed("[2/9] Configuring Passwordless Sudo\n[9/9] Starting Docker Containers\n")
        view.feed("Post-Deployment Verification\n")
        assert progress.labels() == [
            "Checking SSH access...", "Configuring sudo...", "Starting the box...", "Verifying..."]

    def test_an_unknown_step_shows_as_printed(self):
        view, progress, _, _ = make_view()
        view.feed("[3/9] Doing Something New\n")
        assert progress.labels() == ["Doing Something New"]

    def test_steps_of_the_scripts_it_runs_are_not_steps(self):
        # start_box.sh and the restart-policy check number their own steps.
        view, progress, _, _ = make_view()
        view.feed("[9/9] Starting Docker Containers\n")
        view.feed("[1/1] Pulling pre-built Lager Box image...\n[1/2] Checking Docker service...\n")
        assert progress.labels() == ["Starting the box..."]

    def test_lines_split_across_reads_are_joined(self):
        view, progress, _, _ = make_view()
        view.feed("[1/9] Checking SS")
        view.feed("H Access\n")
        assert progress.labels() == ["Checking SSH access..."]

    def test_everything_goes_to_the_log_without_colour(self):
        view, _, log, out = make_view()
        view.feed("\x1b[0;32m[OK] Box is reachable\x1b[0m\r\nplain line\n")
        assert log.getvalue() == "[OK] Box is reachable\nplain line\n"
        assert out.getvalue() == ""

    def test_a_warning_shows_under_the_bar(self):
        view, progress, _, out = make_view()
        view.feed("\x1b[1;33m[WARN] Could not register the SSH key\x1b[0m\n")
        assert "Warning: Could not register the SSH key" in out.getvalue()
        assert view.warnings == ["Could not register the SSH key"]
        assert progress.calls[-2:] == [("pause",), ("resume",)]

    def test_an_error_is_kept_for_the_report_not_shown(self):
        view, _, _, out = make_view()
        view.feed("[ERROR] Could not create a staging directory on the box\n")
        assert out.getvalue() == ""
        assert view.errors == ["Could not create a staging directory on the box"]

    def test_the_tail_keeps_the_last_lines(self):
        view, _, _, _ = make_view()
        view.feed("".join(f"line {i}\n" for i in range(100)))
        assert view.tail[-1] == "line 99" and len(view.tail) == 40

    def test_a_sudo_prompt_reaches_the_terminal(self):
        # ssh -t sends the box's prompt with no newline: waiting for one
        # would hide the prompt for as long as the user does not answer.
        view, progress, _, out = make_view()
        view.feed("[2/9] Configuring Passwordless Sudo\n")
        view.feed("[sudo] password for lagerdata: ")
        # CR LF: ssh -t holds the terminal in raw mode, where a bare LF
        # leaves the prompt indented under the end of the line above.
        assert out.getvalue().endswith("Configuring sudo\r\n[sudo] password for lagerdata: ")
        assert progress.calls[-1] == ("pause",)
        view.feed("\r\nCreating sudoers configuration...\n")
        assert out.getvalue().endswith("[sudo] password for lagerdata: \n")
        assert "Creating sudoers" not in out.getvalue()
        assert progress.calls[-1] == ("resume",)

    def test_a_host_key_question_reaches_the_terminal(self):
        view, _, _, out = make_view()
        view.feed("Are you sure you want to continue connecting (yes/no/[fingerprint])? ")
        assert out.getvalue().endswith("(yes/no/[fingerprint])? ")

    def test_an_ordinary_partial_line_waits_for_its_end(self):
        view, _, _, out = make_view()
        view.feed("Removing dangling Docker images")
        assert out.getvalue() == ""

    def test_interactive_markers_stop_the_bar_and_restart_it(self):
        view, progress, log, _ = make_view()
        view.feed(f"{_deploy_view.INTERACTIVE_BEGIN}\n")
        assert progress.calls[-1] == ("pause",)
        view.feed("[WARN] something\n")
        # Inside the section the bar stays stopped after the warning.
        assert progress.calls[-1] == ("pause",)
        view.feed(f"{_deploy_view.INTERACTIVE_END}\n")
        assert progress.calls[-1] == ("resume",)

    def test_the_start_step_names_what_it_waits_on(self):
        view, progress, _, _ = make_view(build_summary=lambda l: "RUN apt-get install")
        view.feed("Pulling the pre-built image while the current containers keep running...\n")
        assert ("detail", "pulling image") not in progress.calls  # not yet in the step
        view.feed("[9/9] Starting Docker Containers\n")
        view.feed("[INFO] Pulling the pre-built image while the current containers keep running...\n")
        view.feed("#12 [5/40] RUN apt-get install\n")
        view.feed("Oscilloscope daemon is out of date; rebuilding...\n")
        details = [c[1] for c in progress.calls if c[0] == "detail"]
        assert details == ["pulling image", "RUN apt-get install", "scope daemon"]


class TestRunQuietly:
    def run(self, script, timeout=None):
        view, progress, log, out = make_view()
        rc = run_quietly(["bash", "-c", script], env=None, timeout=timeout, view=view)
        return rc, view, progress, log

    def test_output_and_exit_code(self):
        rc, view, progress, log = self.run('echo "[1/9] Checking SSH Access"; echo done; exit 3')
        assert rc == 3
        assert progress.labels() == ["Checking SSH access..."]
        assert log.getvalue() == "[1/9] Checking SSH Access\ndone\n"

    def test_the_script_is_told_it_runs_under_the_bar(self):
        rc, view, _, log = self.run(f'echo "${_deploy_view.PROGRESS_ENV}"')
        assert log.getvalue() == "1\n"

    def test_a_last_line_without_newline_is_kept(self):
        rc, view, _, log = self.run('printf "no newline"')
        assert view.tail == ["no newline"]

    def test_the_timeout_kills_the_script(self):
        with pytest.raises(subprocess.TimeoutExpired):
            self.run("echo started; sleep 30", timeout=1)


class TestLogFiles:
    def test_old_logs_are_pruned(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_deploy_view, "LOG_DIR", tmp_path)
        for i in range(30):
            (tmp_path / f"install-old-{i:02d}.log").write_text("x")
        path = _deploy_view.new_log_path("TEST BOX/1")
        assert path.parent == tmp_path
        assert path.name.startswith("install-TEST_BOX_1-")
        assert len(list(tmp_path.glob("install-*.log"))) == _deploy_view.LOG_KEEP - 1

    def test_the_path_is_shown_from_home(self):
        home = pathlib.Path.home()
        assert _deploy_view.display_path(home / ".lager_cache" / "logs" / "x.log") == \
            "~/.lager_cache/logs/x.log"
        assert _deploy_view.display_path("/elsewhere/x.log") == "/elsewhere/x.log"


class TestInstallUsesTheView:
    def test_verbose_option_exists(self):
        from cli.commands.utility.install import install
        assert "verbose" in {p.name for p in install.params}

    def test_quiet_unless_verbose(self):
        source = INSTALL_PY.read_text()
        # Only on a terminal: piped output and CI logs keep every line.
        assert "quiet = not verbose and sys.stdout.isatty() and os.name != 'nt'" in source
        assert "_deploy_view.run_quietly(" in source

    def test_a_failure_shows_the_log(self):
        import importlib
        install_mod = importlib.import_module("cli.commands.utility.install")
        view, _, _, _ = make_view()
        view.feed("[ERROR] Something broke\nlast line\n")
        from click.testing import CliRunner
        import click

        @click.command()
        def cmd():
            install_mod._report_quiet_failure(view, pathlib.Path.home() / ".lager_cache/logs/i.log")

        out = CliRunner().invoke(cmd).output
        assert "Error: Something broke" in out
        assert "  last line" in out
        assert "Full log: ~/.lager_cache/logs/i.log" in out


class TestUpdateLeaks:
    UPDATE_PY = ROOT / "cli" / "commands" / "utility" / "update.py"

    def test_the_terminal_session_does_not_say_the_connection_closed(self):
        assert "ssh_cmd = ['ssh', '-t', '-o', 'LogLevel=ERROR']" in self.UPDATE_PY.read_text()

    def test_box_settings_ask_first_whether_sudo_needs_a_password(self):
        source = self.UPDATE_PY.read_text()
        probe = source.index("'sudo -n -v', timeout_secs=30")
        note = source.index("Applying box settings (the box asks for its sudo password)")
        assert probe < note


class TestAnUnfinishedDeployFails:
    """A syntax error ended the deploy with the EXIT trap's status, 0, so an
    install reported success over a box it never started."""

    def _harness(self, body, tmp_path):
        script = DEPLOY_SCRIPT.read_text()
        start = script.index('DEPLOY_FINISHED=""')
        end = script.index("trap cleanup_run EXIT") + len("trap cleanup_run EXIT")
        prelude = (
            "set -e\n"
            "print_error() { echo \"[ERROR] $1\"; }\n"
            f"SSH_ERR_FILE={tmp_path / 'err'}\n"
            + script[start:end] + "\n"
        )
        path = tmp_path / "deploy.sh"
        path.write_text(prelude + body)
        return subprocess.run(["bash", str(path)], capture_output=True, text=True)

    def test_the_script_ends_by_saying_it_finished(self):
        assert DEPLOY_SCRIPT.read_text().rstrip().endswith("DEPLOY_FINISHED=1")

    def test_a_syntax_error_is_a_failure(self, tmp_path):
        result = self._harness("echo before\nthen\nDEPLOY_FINISHED=1\n", tmp_path)
        # bash 3.2 (macOS) leaves a syntax error's status at 0, which the
        # EXIT trap turns into 1 with its own message. bash 4+ (Linux CI, the
        # boxes) exits 2 itself, and the trap leaves that alone. Either way
        # the deploy must not report success.
        assert result.returncode in (1, 2), result.returncode
        if result.returncode == 1:
            assert "stopped before its end" in result.stdout
        else:
            assert "syntax error" in result.stderr

    def test_a_finished_run_succeeds(self, tmp_path):
        result = self._harness("echo work\nDEPLOY_FINISHED=1\n", tmp_path)
        assert result.returncode == 0 and "[ERROR]" not in result.stdout

    def test_a_reported_failure_keeps_its_status_and_says_nothing_more(self, tmp_path):
        result = self._harness("exit 3\n", tmp_path)
        assert result.returncode == 3 and "[ERROR]" not in result.stdout


class TestUpdateLockWarning:
    """A box that does not answer the lock request is reported by the lock
    code, mid-update; printed over a live bar, the next redraw tore it apart."""

    def test_the_bar_stops_around_the_lock(self):
        source = (ROOT / "cli" / "commands" / "utility" / "update.py").read_text()
        call = source.index("_release_update_lock = auto_lock_acquire_for_command(")
        before = source[:call].rstrip().splitlines()[-2:]
        assert before == ["    if progress:", "        progress.pause()"]
        after = source[call:].split(")\n", 1)[1].splitlines()[:2]
        assert after == ["    if progress:", "        progress.resume()"]


class TestTheProgressLine:
    """The bar update and install draw: one line that never reaches the last
    column (a wrapped line leaves a row behind on every redraw), one bar
    width per terminal width, and plain text where colour or Unicode would
    not show."""

    def _bar(self, monkeypatch, cols, encoding='utf-8'):
        from cli.commands.utility.update import ProgressBar

        class Out(io.StringIO):
            def isatty(self):
                return False

            @property
            def encoding(self):
                return encoding
        out = Out()
        monkeypatch.setattr(sys, 'stdout', out)
        bar = ProgressBar(total_steps=21)
        monkeypatch.setattr(bar, '_terminal_cols', lambda: cols)
        return bar, out

    def _frames(self, out):
        return [f for f in re.split(r'\x1b\[2K\r', out.getvalue()) if f.strip()]

    @pytest.mark.parametrize('cols', [40, 60, 80, 120, 200])
    def test_no_frame_reaches_the_last_column(self, monkeypatch, cols):
        bar, out = self._bar(monkeypatch, cols)
        for label in ('Checking SSH...', 'Building scope daemon (box still serving)... ' + 'x' * 200):
            bar.update(label)
        bar.set_detail('512 MB / 1.04 GB')
        bar.finish(success=True)
        assert all(len(f.rstrip('\n')) <= cols - 1 for f in self._frames(out))

    def test_the_bar_keeps_its_width_between_steps(self, monkeypatch):
        bar, out = self._bar(monkeypatch, 80)
        bar.update('Short')
        bar.update('A much longer step label that will have to be cut ' * 3)
        widths = {len(re.search(r'[█▏▎▍▌▋▊▉·]+', f).group()) for f in self._frames(out)}
        assert widths == {20}

    def test_a_cut_label_ends_in_an_ellipsis_and_keeps_the_time(self, monkeypatch):
        bar, out = self._bar(monkeypatch, 60)
        bar.update('Building scope daemon (box still serving)... with a long tail')
        frame = self._frames(out)[-1]
        assert re.search(r'…\s+0s$', frame), frame

    def test_the_time_is_against_the_right_edge(self, monkeypatch):
        bar, out = self._bar(monkeypatch, 90)
        bar.update('Pulling image...')
        frame = self._frames(out)[-1]
        assert len(frame) == 89 and frame.endswith(' 0s'), repr(frame)
        assert re.search(r'1/21  Pulling image\.\.\. +0s$', frame)

    def test_the_last_frame_says_complete_with_no_mark(self, monkeypatch):
        bar, out = self._bar(monkeypatch, 90)
        bar.update('Verifying...')
        bar.finish(success=True)
        last = self._frames(out)[-1].rstrip('\n')
        assert re.match(r'^    █{20}  Update Complete! +0s$', last), repr(last)
        assert '✓' not in out.getvalue() and '21/21' not in last

    def test_install_says_install_complete(self):
        assert "done_text='Install Complete!'" in INSTALL_PY.read_text()

    def test_plain_ascii_and_no_colour_off_a_utf8_terminal(self, monkeypatch):
        bar, out = self._bar(monkeypatch, 80, encoding='ascii')
        bar.update('Pulling image...')
        bar.finish(success=False)
        text = out.getvalue()
        assert '\x1b[3' not in text and '\x1b[2m' not in text  # no colour off a TTY
        assert all(ord(ch) < 128 for ch in text)
        assert 'Failed' in text.splitlines()[-1]

    def test_a_dry_run_says_check_complete(self):
        source = (ROOT / "cli" / "commands" / "utility" / "update.py").read_text()
        assert "_bar_done = 'Check Complete!' if check else 'Update Complete!'" in source
        # All three places update makes its bar.
        assert source.count("total_steps=_PROGRESS_TOTAL_STEPS, done_text=_bar_done)") == 3
        assert "ProgressBar(total_steps=_PROGRESS_TOTAL_STEPS)" not in source


class TestUsb202NoticeUnderTheBar:
    def test_the_bar_stops_for_the_usb202_notice(self):
        source = (ROOT / "cli" / "commands" / "utility" / "update.py").read_text()
        notice = source.index("click.secho('USB-202 in use on this box")
        block = source[source.rindex("    if usb202_detected:", 0, notice):notice + 300]
        assert block.index("progress.pause()") < block.index("click.secho('USB-202 in use")
        assert "progress.resume()" in block[block.index("click.secho('USB-202 in use"):]


class TestAResizeLeavesNoFragments:
    """A terminal that reflows on resize rewraps the frame already drawn; the
    next draw must erase every row of it, not only the cursor's."""

    def _bar(self, monkeypatch, cols):
        from cli.commands.utility.update import ProgressBar

        class Out(io.StringIO):
            def isatty(self):
                return False
        monkeypatch.setattr(sys, 'stdout', Out())
        bar = ProgressBar(total_steps=21)
        size = {'cols': cols}
        monkeypatch.setattr(bar, '_terminal_cols', lambda: size['cols'])
        return bar, size, sys.stdout

    def test_narrowing_clears_every_row_the_old_frame_now_takes(self, monkeypatch):
        bar, size, out = self._bar(monkeypatch, 120)
        bar.update('Upgrading host CA certificates...')   # drawn 119 wide
        out.seek(0); out.truncate()
        size['cols'] = 50                                   # 119 wide is now 3 rows
        bar._render()
        assert out.getvalue().startswith('\x1b[2K' + '\x1b[1A\x1b[2K' * 2 + '\r')

    def test_same_width_clears_one_row(self, monkeypatch):
        bar, size, out = self._bar(monkeypatch, 80)
        bar.update('Pulling image...')
        out.seek(0); out.truncate()
        bar._render()
        assert out.getvalue().startswith('\x1b[2K\r')
        assert '\x1b[1A' not in out.getvalue()

    def test_after_a_pause_nothing_above_is_erased(self, monkeypatch):
        # pause() clears the frame; a warning then prints on its own line, and
        # the next frame must not climb into it.
        bar, size, out = self._bar(monkeypatch, 120)
        bar.update('Checking host ports...')
        bar.pause()
        out.seek(0); out.truncate()
        size['cols'] = 40
        bar._render()
        assert '\x1b[1A' not in out.getvalue()


class TestNotesAndRawMode:
    def test_a_note_shows_as_plain_text(self):
        view, progress, _, out = make_view()
        view.feed("[NOTE] J-Link is proprietary software from SEGGER; terms: https://x\n")
        assert out.getvalue() == "  J-Link is proprietary software from SEGGER; terms: https://x\r\n"
        assert "Warning" not in out.getvalue() and view.warnings == []

    def test_warnings_end_in_cr_lf(self):
        view, _, _, out = make_view()
        view.feed("[WARN] something\n")
        assert out.getvalue().endswith("Warning: something\r\n")

    def test_the_jlink_licence_is_a_note(self):
        script = DEPLOY_SCRIPT.read_text()
        assert 'print_note "J-Link is proprietary software from SEGGER' in script
        assert 'print_warning "Note: J-Link' not in script


class TestInstallTimeAndLock:
    def test_the_time_stops_before_the_add_box_question(self):
        source = INSTALL_PY.read_text()
        taken = source.index("install_elapsed = time.monotonic() - deploy_started")
        assert taken < source.index('click.confirm("Add this box to your configuration?"')
        assert "f\"in {_format_elapsed(install_elapsed)}\"" in source

    def test_install_expects_no_lock_server_on_a_fresh_box(self):
        source = INSTALL_PY.read_text()
        call = source[source.index("with auto_lock_around_command("):]
        assert "quiet_unreachable=True" in call[:600]

    def test_the_unreachable_lock_warning_is_plain(self):
        import requests
        from cli.box_storage import _lock_failure_reason
        refused = requests.exceptions.ConnectionError(
            "HTTPConnectionPool(host='10.0.0.1', port=9000): Max retries exceeded "
            "(Caused by NewConnectionError('[Errno 61] Connection refused'))")
        assert _lock_failure_reason(refused) == 'nothing is listening on port 9000: lager is not running'
        assert _lock_failure_reason(requests.exceptions.ReadTimeout()) == 'no reply in time'

    def test_quiet_unreachable_hides_only_the_unreachable_case(self, monkeypatch, capsys):
        import requests
        import cli.box_storage as bs

        def refuse(*a, **k):
            raise requests.exceptions.ConnectionError('Connection refused')
        monkeypatch.setattr('requests.get', refuse)
        monkeypatch.setattr('requests.post', refuse)
        assert bs.acquire_box_lock('10.0.0.1', 'b', 'me', quiet_unreachable=True)[0] == 'unreachable'
        assert 'did not answer' not in capsys.readouterr().err
        bs.acquire_box_lock('10.0.0.1', 'b', 'me')
        assert 'continuing without a lock' in capsys.readouterr().err


class TestReviewFollowUps:
    UPDATE_PY = ROOT / "cli" / "commands" / "utility" / "update.py"

    def test_a_cold_build_is_quoted_at_the_measured_eleven_minutes(self):
        source = self.UPDATE_PY.read_text()
        assert "~6 min" not in source
        assert source.count("'~11 min (fresh build possible)'") == 2

    def test_a_local_image_source_says_whether_it_holds_usb202(self):
        source = self.UPDATE_PY.read_text()
        assert "f'local:{new_build_hash}:usb202={\"1\" if usb202_on else \"0\"}'" in source

    def test_release_checks_skip_release_candidates(self):
        for name in ('release-validation.yml', 'lager-rs-api-check.yml'):
            text = (ROOT / '.github' / 'workflows' / name).read_text()
            assert "tags: ['v*', '!v*-rc*']" in text, name
        publish = (ROOT / '.github' / 'workflows' / 'box-image-publish.yml').read_text()
        assert "(-rc[0-9]+)?$" in publish
