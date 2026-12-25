"""Repair of test methods an attempt added to an existing test class."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.orchestration.diagnostics.debug_feedback import (
    _class_lacking_a_name,
    build_bounded_debug_repair_changed_file_context,
)
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    added_test_names,
    replace_in_attempt_appended_test,
)

BASELINE = """import unittest


class CacheTest(unittest.TestCase):
    def make(self):
        return {}

    def test_empty(self):
        self.assertEqual(self.make(), {})
"""
ADDED = """
    def test_peek(self):
        timer.advance(3)
        self.assertIsNone(self.make().get(1))
"""
OWNED = AttemptAppendedTest(BASELINE.encode(), ADDED.encode())


def _replace(old: str, new: str):
    return replace_in_attempt_appended_test(
        OWNED, OWNED.content, {"op": "replace_in_file", "old": old, "new": new}
    )


def test_an_added_method_can_be_corrected():
    updated, reason = _replace("timer.advance(3)", "timer.time += 3")

    assert reason is None
    assert updated.decode() == BASELINE + ADDED.replace(
        "timer.advance(3)", "timer.time += 3"
    )


def test_added_methods_are_named_as_pytest_reports_them():
    assert added_test_names(OWNED) == {"CacheTest::test_peek"}


@pytest.mark.parametrize(
    "old, new, reason",
    [
        ("return {}", "return {1: 1}", "protected_baseline_content"),
        (ADDED, "\n        self.skipTest('x')\n" + ADDED, "protected_baseline_content"),
        (ADDED, "\n", "appended_test_structure_changed"),
        (
            "        self.assertIsNone(self.make().get(1))\n",
            "        pass\n",
            "appended_test_structure_changed",
        ),
        # A new member could replace an original or inherited one.
        (
            ADDED,
            ADDED + "\n    def make(self):\n        return {}\n",
            "appended_test_structure_changed",
        ),
        (
            ADDED,
            ADDED + "\n    def setUp(self):\n        self.skipTest('x')\n",
            "appended_test_structure_changed",
        ),
        (ADDED, ADDED + "\n    test_empty = None\n", "appended_test_structure_changed"),
        (
            ADDED,
            ADDED + "\n\nclass CacheTest:\n    pass\n",
            "appended_test_structure_changed",
        ),
    ],
)
def test_everything_else_stays_protected(old, new, reason):
    assert _replace(old, new) == (OWNED.content, reason)


HELPER = """class Mixin:
    class Timer:
        def __init__(self):
            self.time = 0

        def tick(self):
            self.time += 1
"""
OUTPUT = """>       timer.advance(3)
E       AttributeError: 'Timer' object has no attribute 'advance'
tests/test_ttl.py:3: AttributeError
"""


@pytest.fixture
def project(tmp_path):
    files = {
        "tests/__init__.py": HELPER,
        "tests/test_ttl.py": "from . import Mixin\n\ntimer = Mixin.Timer()\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


def test_the_class_that_lacks_the_name_is_shown(project):
    heading, text = _class_lacking_a_name(OUTPUT, project)

    assert heading == "--- class Timer in tests/__init__.py [READ-ONLY]"
    assert "def tick(self):" in text and "self.time = 0" in text


def test_a_large_class_is_reduced_to_its_methods(project):
    path = project / "tests/__init__.py"
    path.write_text(HELPER + "\n".join(f"            # {n:060}" for n in range(20)))
    path.write_text(
        path.read_text() + "\n\n        def last(self, a=1):\n            pass\n"
    )

    text = _class_lacking_a_name(OUTPUT, project)[1]
    assert text == "class Timer: __init__(self), tick(self), last(self, a=1)"


@pytest.mark.parametrize("output", ["", "'dict' object has no attribute 'advance'"])
def test_nothing_is_shown_for_other_classes(project, output):
    assert _class_lacking_a_name(output, project) == []


def test_an_ambiguous_name_is_not_shown(project):
    path = project / "tests/test_ttl.py"
    path.write_text(path.read_text() + "\nclass Timer:\n    pass\n")
    assert _class_lacking_a_name(OUTPUT, project) == []


def test_the_class_is_shown_even_when_other_files_fill_the_space(project):
    names = [f"mod{n}.py" for n in range(3)]
    for name in names:
        (project / name).write_text("value = 1  # filler text\n" * 200)
    envelope = SimpleNamespace(
        workspace_path=str(project),
        changed_files=names,
        pytest_excerpt=OUTPUT,
        stdout_excerpt="",
        stderr_excerpt="",
    )

    text, metadata = build_bounded_debug_repair_changed_file_context(envelope)

    assert text.endswith("self.time += 1") and "class Timer" in text
    assert "--- mod0.py" in text and "--- mod1.py" in text
    assert len(text) <= 3000
