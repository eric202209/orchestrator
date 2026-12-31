"""Added tests start from what the project's own tests use."""

from __future__ import annotations

from app.models import TaskStatus
from app.services.orchestration.planning import source_materialization as sm
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

SOURCE = "class Cache:\n    def get(self, key):\n        return key\n"
HELPERS = (
    "import unittest\n\n\n"
    + "class Unused:\n    def nothing(self):\n        return 0\n\n\n"
    + "class Timed(unittest.TestCase):\n"
    + "    class Timer:\n        def tick(self):\n            self.time += 1\n\n"
    + "".join(
        f"    def test_shared_{n}(self):\n        self.assertEqual({n}, {n})\n\n"
        for n in range(200)
    )
)
TESTS = (
    '"""Cache tests."""\n\nfrom . import Timed\n\n\n'
    + "".join(
        f"def test_other_{n}():\n    assert {n} == {n}  # filler\n\n\n"
        for n in range(200)
    )
    + "def make_cache(size):\n    return Cache(size)\n\n\n"
    + "def test_get_expired():\n    assert make_cache(1).get('expired') is None\n"
)
TASK = (
    "Add peek(key) to Cache in pkg/cache.py. Like get, an expired item is "
    "missing. Add tests to tests/test_cache.py."
)


def _materialize(root, files, task=TASK):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = sm.materialize_planner_source_context(root, task_description=task)
    assert result.materialized_source_bytes <= result.maximum_total_source_bytes
    return result.file_map()


def test_helpers_and_the_closest_tests_are_shown(tmp_path):
    files = _materialize(
        tmp_path,
        {
            "pkg/cache.py": SOURCE,
            "tests/__init__.py": HELPERS,
            "tests/test_cache.py": TESTS,
        },
    )
    shown = files["tests/test_cache.py"]
    assert "from . import Timed\n" in shown.content
    assert "def make_cache(size):\n    return Cache(size)\n" in shown.content
    assert "def test_get_expired():" in shown.content
    assert shown.expected
    helper = files["tests/__init__.py"]
    assert "def tick(self):\n            self.time += 1\n" in helper.content
    assert "test_shared_" not in helper.content and "Unused" not in helper.content
    # Shown for reading only: the Task did not name it.
    assert not helper.expected and not helper.creation_authorized
    assert files["pkg/cache.py"].content == SOURCE


def test_fixtures_are_found_by_parameter_name(tmp_path):
    files = _materialize(
        tmp_path,
        {
            "pkg/cache.py": SOURCE,
            "tests/conftest.py": (
                "import pytest\n\n\n@pytest.fixture\ndef clock():\n    return [0]\n\n\n"
                "@pytest.fixture\ndef unused():\n    return 1\n"
            ),
            "tests/test_cache.py": "def test_get(clock):\n    assert clock\n",
        },
    )
    fixtures = files["tests/conftest.py"].content
    assert "@pytest.fixture\ndef clock():\n    return [0]\n" in fixtures
    assert "unused" not in fixtures


def test_a_helper_outside_the_project_is_not_read(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("def helper():\n    return 'private'\n")
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "common.py").symlink_to(outside)
    files = _materialize(
        root,
        {
            "pkg/cache.py": SOURCE,
            "tests/test_cache.py": "from ....outside import helper\n"
            "from common import helper\n\n\ndef test_a():\n    helper()\n",
        },
    )
    assert set(files) == {"pkg/cache.py", "tests/test_cache.py"}


# --- Repair -------------------------------------------------------------------

UNCHANGED = "exactly the same failure when the Task's source changes are left out"


def test_repair_learns_that_a_test_contradicts_existing_behaviour(attempt):
    added = c4.ADDED_TEST + (
        "\n\ndef test_next_still_receives():\n"
        '    piles = {"B": []}\n'
        '    transfer(piles, ["A", "B"], "A")\n'
        '    assert piles["B"] == [["B"]]\n'
    )
    facts = attempt({"output": "not json"}, added=added)

    prompt = facts.prompts[0]
    assert f"{UNCHANGED}: test_next_still_receives." in prompt


def test_a_failure_the_change_influences_is_not_described_so(attempt):
    facts = attempt({"output": "not json"})

    assert "test_skips_eliminated" in facts.prompts[0]
    assert UNCHANGED not in facts.prompts[0]


SECOND_DEFINITION = {
    "op": "append_file",
    "path": c4.SOURCE,
    "content": "\n\n" + c4.FIXED_TALLY,
}


def test_a_repair_that_defines_a_function_twice_is_corrected_once(attempt):
    facts = attempt(c4._repair(SECOND_DEFINITION), c4._repair(c4.FIX))

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 2
    assert "transfer: defines it a second time" in facts.prompts[1]
    # The exact current text, to be replaced instead.
    assert "def transfer(piles, ballot, loser):" in facts.prompts[1]


def test_the_same_mistake_again_is_refused_and_changes_nothing(attempt):
    again = c4._repair(SECOND_DEFINITION)
    facts = attempt(again, again, c4._repair(c4.FIX))

    c4.assert_left_to_review(facts)
    assert len(facts.prompts) == 2
    assert {run.files[c4.SOURCE] for run in facts.pytest_runs} == {c4.FIXED_TALLY}
