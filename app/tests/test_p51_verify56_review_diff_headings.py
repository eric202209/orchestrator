"""The review diff names the existing functions a hunk changes."""

import difflib

from app.services.workspace.baseline_promotion_service import (
    _name_changed_functions,
    _text_lines,
)

BODY = "".join(f"    step_{n} = {n}\n" for n in range(12))
SOURCE = (
    "LIMIT = 1\n\n\n"
    "@cache\ndef first(value):\n" + BODY + "    return value\n\n\n"
    "class Box:\n"
    "    def size(self):\n        return 1\n\n"
    "    def other(self):\n        return 2\n"
)


def _headings(after, before=SOURCE):
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    plain = list(difflib.unified_diff(old, new, "a", "b"))
    named = list(_name_changed_functions(iter(plain), old, new))
    # Only the headers may differ, and only by what follows them.
    assert len(named) == len(plain)
    headings = []
    for line, original in zip(named, plain):
        if original.startswith("@@"):
            assert line.startswith(original.rstrip()) and line.endswith("\n")
            headings.append(line[len(original.rstrip()) :].strip())
        else:
            assert line == original
    return headings


def test_a_change_far_from_the_def_line_names_the_function():
    assert _headings(SOURCE.replace("step_9 = 9", "step_9 = 0")) == ["first"]


def test_methods_are_named_with_their_class_and_neighbours_are_not():
    assert _headings(SOURCE.replace("return 1", "return 3")) == ["Box.size"]


def test_code_put_between_a_decorator_and_its_function_names_the_function():
    after = SOURCE.replace("def first", "def added():\n    pass\n\n\ndef first")
    assert _headings(after) == ["first"]


def test_a_line_added_at_the_end_and_a_removed_function_are_named():
    assert _headings(SOURCE + "        # end\n        self.x = 1\n") == ["Box.other"]
    assert _headings(SOURCE.replace(BODY, "")) == ["first"]
    removed = SOURCE.replace("    def other(self):\n        return 2\n", "")
    assert _headings(removed) == ["Box.other"]


def test_new_functions_and_other_statements_are_not_named():
    assert _headings(SOURCE + "\n\ndef added():\n    return 1\n") == [""]
    assert _headings(SOURCE.replace("LIMIT = 1", "LIMIT = 2")) == [""]


def test_two_hunks_are_named_separately():
    after = SOURCE.replace("step_1 = 1", "step_1 = 0").replace("return 2", "return 3")
    assert _headings(after) == ["first", "Box.other"]


def test_what_cannot_be_read_stays_a_plain_diff():
    assert _headings(SOURCE + "def broken(:\n") == [""]
    assert _headings(SOURCE.replace("return 1", "return 3") + "# \x0c\n") == [""]


def test_lines_are_counted_as_git_counts_them():
    text = "a\x0cb\nc\r\n\u2028d\re"
    assert _text_lines(text) == ["a\x0cb\n", "c\r\n", "\u2028d\re"]
    assert _text_lines("") == []
