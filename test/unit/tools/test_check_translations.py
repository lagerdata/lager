# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the --reflow, --completeness and --record modes of tools/check_translations.py."""

import importlib.util
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "tools" / "check_translations.py"


def _load(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("check_translations", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "SOURCE", tmp_path)
    (tmp_path / "zh").mkdir()
    return mod


def test_reflow_joins_a_cjk_soft_break(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    page = tmp_path / "zh" / "page.mdx"
    page.write_text("第一行\n第二行\n")
    assert mod.reflow("zh") == 1
    assert page.read_text() == "第一行第二行\n"
    assert mod.soft_breaks(page) == []


def test_reflow_drops_a_single_trailing_space_before_the_break(tmp_path, monkeypatch):
    # soft_breaks() reports a break after "第一行 " (one trailing space is
    # not the two-space hard break). The join must not keep that space: it
    # would render as the same stray gap, and the gate would no longer see it.
    mod = _load(tmp_path, monkeypatch)
    page = tmp_path / "zh" / "page.mdx"
    page.write_text("第一行 \n第二行\n")
    assert mod.soft_breaks(page) == [1]
    assert mod.reflow("zh") == 1
    assert page.read_text() == "第一行第二行\n"


def test_reflow_keeps_a_two_space_hard_break(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    page = tmp_path / "zh" / "page.mdx"
    page.write_text("第一行  \n第二行\n")
    assert mod.reflow("zh") == 0
    assert page.read_text() == "第一行  \n第二行\n"


# A fence inside a numbered list item is indented to the item's content, four
# spaces after "1.  ". CommonMark reads it as a fence; the structure counters
# must too, or a dropped list-item code block goes unreported and the lines
# inside it are counted as page structure.
_LIST_ITEM_FENCE = (
    "1.  **Save the config.**\n"
    "\n"
    "    ```yaml\n"
    "    nets:\n"
    "      - name: VDD\n"
    "      - name: GND\n"
    "    ```\n"
    "\n"
    "2.  **Run it.**\n"
)


def test_structure_counts_a_fence_indented_inside_a_list_item(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    page = tmp_path / "page.mdx"
    page.write_text(_LIST_ITEM_FENCE)
    counts, unbalanced = mod.structure(page)
    assert not unbalanced
    assert counts["code fences"] == 1
    assert counts["numbered items"] == 2
    # The YAML list is code, not two bullets of page content.
    assert counts["bullets"] == 0


def test_fenced_line_with_an_info_string_does_not_close_an_open_block(tmp_path, monkeypatch):
    # A closing fence may be followed only by spaces (CommonMark); "```bash"
    # inside an open block is content, not the end of the block.
    mod = _load(tmp_path, monkeypatch)
    lines = ["```markdown", "```bash", "- not a bullet", "```", "", "- a bullet"]
    inside, opened, unbalanced = mod.fenced(lines)
    assert inside == [True, True, True, True, False, False]
    assert opened == 1
    assert not unbalanced


def test_completeness_reports_a_dropped_list_item_code_block(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "DOCS", tmp_path)
    (tmp_path / "page.mdx").write_text(_LIST_ITEM_FENCE)
    (tmp_path / "zh" / "page.mdx").write_text(
        "1.  **保存配置。**\n"
        "\n"
        "2.  **运行。**\n"
    )
    failures = mod.completeness()
    assert len(failures) == 1
    assert "code fences: en 1 vs zh 0" in failures[0]


def _run_record(mod, monkeypatch, tmp_path, target):
    monkeypatch.setattr(mod, "MANIFEST", tmp_path / "translations.json")
    monkeypatch.setattr("sys.argv", ["check_translations.py", "--record", str(target)])
    return mod.main()


def test_record_fails_for_an_english_page_with_no_translation(tmp_path, monkeypatch, capsys):
    mod = _load(tmp_path, monkeypatch)
    english = tmp_path / "page.mdx"
    english.write_text("# Page\n")
    assert _run_record(mod, monkeypatch, tmp_path, english) == 1
    out = capsys.readouterr()
    assert "recorded" not in out.out
    assert "no translation" in out.err
    assert not (tmp_path / "translations.json").exists()


def test_record_stamps_an_english_page_that_has_a_translation(tmp_path, monkeypatch, capsys):
    mod = _load(tmp_path, monkeypatch)
    english = tmp_path / "page.mdx"
    english.write_text("# Page\n")
    (tmp_path / "zh" / "page.mdx").write_text("# 页面\n")
    assert _run_record(mod, monkeypatch, tmp_path, english) == 0
    assert "page.mdx" in mod.load_manifest()["zh"]
