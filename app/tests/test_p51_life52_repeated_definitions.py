"""Repair may correct a function by writing it again."""

from __future__ import annotations

import pytest

from app.services.orchestration.diagnostics.signature_guard import (
    check_bounded_debug_repair_signature_contract,
    merge_repeated_definitions,
)

ORIGINAL = "def load(path):\n    return path\n"
ADDED = "\n\nclass Mask:\n    def process(self, stream):\n        return stream.ttype\n"
CORRECTED = "class Mask:\n    def process(self, tokens):\n        return tokens\n"


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "before").mkdir()
    (tmp_path / "now").mkdir()
    (tmp_path / "before/tool.py").write_text(ORIGINAL)
    (tmp_path / "now/tool.py").write_text(ORIGINAL + ADDED)
    return tmp_path


def _merge(workspace, *ops, known=True):
    change_set = {"snapshot_path": str(workspace / "before")} if known else None
    merged = merge_repeated_definitions(
        list(ops), project_dir=workspace / "now", change_set=change_set
    )
    problems = check_bounded_debug_repair_signature_contract(
        project_dir=workspace / "now", ops=merged, change_set=change_set
    )
    return merged, [item.violation_type for item in problems]


def _append(content, path="tool.py"):
    return {"op": "append_file", "path": path, "content": content}


def test_a_corrected_copy_takes_the_place_of_the_attempts_own(workspace):
    merged, problems = _merge(workspace, _append("\n\n" + CORRECTED))

    assert merged == [
        {
            "op": "replace_in_file",
            "path": "tool.py",
            "old": ADDED.strip(),
            "new": CORRECTED.strip(),
        }
    ]
    assert problems == []


def test_an_exact_copy_is_dropped_and_the_rest_is_kept(workspace):
    other = {"op": "replace_in_file", "path": "cli.py", "old": "a", "new": "b"}
    merged, _ = _merge(workspace, _append(ADDED), other)
    assert merged == [other]

    merged, _ = _merge(workspace, _append(ADDED + "\n\nLIMIT = 3\n"))
    assert [item["content"].strip() for item in merged] == ["LIMIT = 3"]


def test_a_copy_inserted_next_to_other_code_is_dropped(workspace):
    insert = {
        "op": "replace_in_file",
        "path": "tool.py",
        "old": ORIGINAL,
        "new": ADDED.strip() + "\n\n\n" + ORIGINAL,
    }
    other = {"op": "replace_in_file", "path": "cli.py", "old": "a", "new": "b"}
    assert _merge(workspace, insert, other)[0] == [other]


def test_an_original_function_is_not_rewritten_this_way(workspace):
    copy = _append("\n\ndef load(path):\n    return None\n")
    assert _merge(workspace, copy) == ([copy], ["duplicate_definition"])


def test_without_the_original_project_only_copies_are_dropped(workspace):
    corrected = _append("\n\n" + CORRECTED)
    assert _merge(workspace, corrected, known=False)[0] == [corrected]


def test_test_files_are_left_alone(workspace):
    test = "def test_a():\n    assert load(1) == 1\n"
    (workspace / "now/test_tool.py").write_text(test)
    weaker = _append("\n\ndef test_a():\n    pass\n", "test_tool.py")
    assert _merge(workspace, weaker)[0] == [weaker]


def test_an_ordinary_replacement_is_unchanged(workspace):
    edit = {
        "op": "replace_in_file",
        "path": "tool.py",
        "old": ADDED.strip(),
        "new": CORRECTED,
    }
    assert _merge(workspace, edit) == ([edit], [])
