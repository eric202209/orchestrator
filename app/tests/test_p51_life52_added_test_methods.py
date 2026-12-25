"""Repair of test methods an attempt added to an existing test class."""

from __future__ import annotations


import pytest

from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    added_test_names,
    fixture_names,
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


APPENDED = "\n\ndef test_raises():\n    with pytest.raises(KeyError):\n        {}[1]\n"


def _import(new: str, *, baseline: str = BASELINE, added: str = APPENDED):
    owned = AttemptAppendedTest(baseline.encode(), added.encode())
    first = baseline.splitlines()[0]
    operation = {"op": "replace_in_file", "old": first, "new": f"{new}\n{first}"}
    return replace_in_attempt_appended_test(owned, owned.content, operation)


def test_an_import_for_an_added_test_is_put_next_to_it():
    """The model writes it at the top, where the original part is protected."""

    updated, reason = _import("import pytest")

    assert reason is None
    assert updated.decode() == BASELINE + "\n\nimport pytest\n" + APPENDED


def test_an_import_for_an_added_method_follows_the_class():
    updated, reason = _import("import pytest", added=ADDED)

    assert reason is None
    assert updated.decode().startswith(BASELINE + ADDED.rstrip("\n"))
    assert updated.decode().endswith("\n\n\nimport pytest\n")


@pytest.mark.parametrize(
    "new, reason",
    [
        ("import pytest\npytest.skip()", "protected_baseline_content"),
        ("import other as unittest", "appended_test_structure_changed"),
        ("from other import *", "appended_test_structure_changed"),
    ],
)
def test_nothing_but_a_new_name_reaches_the_file_that_way(new, reason):
    assert _import(new)[1] == reason


HELPERS = b"""import pytest

@pytest.fixture(autouse=True)
def patched(monkeypatch): ...

@pytest.fixture(name="db")
def _database(): ...

settings = pytest.fixture(lambda: {})

def build(): ...
"""


@pytest.mark.parametrize(
    "new, allowed",
    [
        ("from helpers import build", True),
        # Runs for every test of the file, without any of them naming it.
        ("from helpers import patched", False),
        ("from helpers import patched as other", False),
        # Replaces the fixture that a conftest fixture asks for.
        ("from fakes import db", False),
        ("from helpers import settings", False),
        ("from fakes import root as tmp_path_factory", False),
        ("from fakes import start as setUpModule", False),
    ],
)
def test_an_import_brings_no_fixture_into_the_original_tests(new, allowed):
    owned = AttemptAppendedTest(
        BASELINE.encode(), APPENDED.encode(), fixtures=fixture_names([HELPERS])
    )
    first = BASELINE.splitlines()[0]
    operation = {"op": "replace_in_file", "old": first, "new": f"{new}\n{first}"}
    reason = replace_in_attempt_appended_test(owned, owned.content, operation)[1]
    assert reason == (None if allowed else "appended_test_structure_changed")


def test_an_added_fixture_does_not_become_autouse():
    added = (
        "\n\nimport pytest\n\n\n@pytest.fixture\ndef mine():\n    return 1\n" + APPENDED
    )
    owned = AttemptAppendedTest(BASELINE.encode(), added.encode())
    for new, reason in (
        ("@pytest.fixture(autouse=True)\n", "appended_test_structure_changed"),
        ('@pytest.fixture(scope="module")\n', None),
    ):
        operation = {"op": "replace_in_file", "old": "@pytest.fixture\n", "new": new}
        assert (
            replace_in_attempt_appended_test(owned, owned.content, operation)[1]
            == reason
        )
