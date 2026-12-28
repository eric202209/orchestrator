"""Code inserted before a decorated function does not take its decorators."""

import pytest

from app.services.orchestration.planning.normalization import (
    normalize_insertions_below_decorators,
)

SOURCE = """from functools import lru_cache


@lru_cache(
    maxsize=8
)
@staticmethod
def kept(value):
    return value


class Box:
    @property
    def size(self):
        return 1

    def plain(self):
        return 2
"""
ADDED = "def added():\n    return 0\n\n\n"
METHOD = "def added(self):\n        return 0\n\n    "


def _apply(root, old, new, *, first=(), task="Add a function added."):
    (root / "m.py").write_text(SOURCE)
    ops = [*first, {"op": "replace_in_file", "path": "m.py", "old": old, "new": new}]
    plan = [{"step_number": 1, "ops": ops}]
    steps, report = normalize_insertions_below_decorators(
        plan, project_dir=root, task_text=task
    )
    placed = steps[0]["ops"][-1]
    assert SOURCE.count(placed["old"]) == 1
    return report["changed"], SOURCE.replace(placed["old"], placed["new"])


def test_a_function_goes_above_all_decorators(tmp_path):
    changed, text = _apply(tmp_path, "def kept", ADDED + "def kept")
    assert changed and text == SOURCE.replace("@lru_cache(", ADDED + "@lru_cache(")


@pytest.mark.parametrize("indent", ["", "    "], ids=["in_line", "whole_line"])
def test_a_method_goes_above_the_property(tmp_path, indent):
    old = indent + "def size(self):"
    changed, text = _apply(tmp_path, old, indent + METHOD + "def size(self):")
    assert changed and text == SOURCE.replace("@property", METHOD + "@property")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("def plain", METHOD + "def plain"),
        ("def kept(value):", "def kept(value, more=1):"),
        ("def kept", "@wraps\ndef kept"),
        ("def kept", ADDED + "@lru_cache\ndef kept"),
        ("def kept", "# a comment\ndef kept"),
        ("return value", "value += 1\n    return value"),
        ("def missing", ADDED + "def missing"),
    ],
    ids=["undecorated", "edit", "decorator", "own", "comment", "body", "absent"],
)
def test_anything_else_stays_as_it_was(tmp_path, old, new):
    if old == "def missing":
        plan = [{"ops": [{"op": "replace_in_file", "path": "m.py", "old": old}]}]
        assert not normalize_insertions_below_decorators(
            plan, project_dir=tmp_path, task_text=""
        )[1]["changed"]
        return
    assert _apply(tmp_path, old, new) == (False, SOURCE.replace(old, new))


def test_a_file_changed_before_is_left_alone(tmp_path):
    before = {"op": "append_file", "path": "m.py", "content": "X = 1\n"}
    changed, _ = _apply(tmp_path, "def kept", ADDED + "def kept", first=[before])
    assert not changed


@pytest.mark.parametrize("path", ["../m.py", "missing.py", "a\0.py"])
def test_a_path_that_cannot_be_read_changes_nothing(tmp_path, path):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "m.py").write_text(SOURCE)
    operation = {"op": "replace_in_file", "path": path, "old": "def kept"}
    plan = [{"ops": [{**operation, "new": ADDED + "def kept"}]}]
    steps, report = normalize_insertions_below_decorators(
        plan, project_dir=root, task_text=""
    )
    assert steps == plan and not report["changed"]


@pytest.mark.parametrize(
    "task", ["Move the decorator of kept to added.", "Put @lru_cache on added instead."]
)
def test_a_task_about_decorators_keeps_the_order_of_the_plan(tmp_path, task):
    new = ADDED + "def kept"
    expected = (False, SOURCE.replace("def kept", new))
    assert _apply(tmp_path, "def kept", new, task=task) == expected
