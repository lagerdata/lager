# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for cli/core/tui_keys.py CopyOrQuitMixin.

The battery and supply TUI suites drive Ctrl+C end to end for two cases: a
selection inside the focused Input (copied) and no selection at all (quit).
These tests cover the branches those suites do not reach: text selected on
the screen outside the focused widget (for example in the command log), and
no widget focused at all.
"""

from __future__ import annotations

import importlib

tui_keys = importlib.import_module('cli.core.tui_keys')


class _Screen:
    def __init__(self, selected):
        self._selected = selected

    def get_selected_text(self):
        return self._selected


class _Focused:
    def __init__(self, selected_text):
        self.selected_text = selected_text


class _App(tui_keys.CopyOrQuitMixin):
    def __init__(self, focused, screen_selected):
        self.focused = focused
        self.screen = _Screen(screen_selected)
        self.copied = []
        self.quit_calls = 0

    def copy_to_clipboard(self, text):
        self.copied.append(text)

    def action_quit(self):
        self.quit_calls += 1


def test_focused_selection_wins_over_the_screen_selection():
    app = _App(_Focused('soc'), screen_selected='log line')
    app.action_copy_or_quit()
    assert app.copied == ['soc']
    assert app.quit_calls == 0


def test_screen_selection_is_copied_when_the_focused_widget_has_none():
    # Text selected with the mouse in the log, while the Input keeps focus.
    app = _App(_Focused(''), screen_selected='log line')
    app.action_copy_or_quit()
    assert app.copied == ['log line']
    assert app.quit_calls == 0


def test_screen_selection_is_copied_when_nothing_is_focused():
    app = _App(None, screen_selected='log line')
    app.action_copy_or_quit()
    assert app.copied == ['log line']
    assert app.quit_calls == 0


def test_a_focused_widget_without_selection_support_falls_back_to_the_screen():
    app = _App(object(), screen_selected='log line')
    app.action_copy_or_quit()
    assert app.copied == ['log line']
    assert app.quit_calls == 0


def test_no_selection_anywhere_quits_without_copying():
    # Screen.get_selected_text() returns None when nothing is selected.
    app = _App(None, screen_selected=None)
    app.action_copy_or_quit()
    assert app.copied == []
    assert app.quit_calls == 1


def test_the_binding_is_a_priority_ctrl_c_to_copy_or_quit():
    binding = tui_keys.COPY_OR_QUIT_BINDING
    assert binding.key == 'ctrl+c'
    assert binding.action == 'copy_or_quit'
    assert binding.priority is True
