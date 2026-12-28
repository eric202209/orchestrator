"""Repair of tests the attempt added: progress, correction and retirement."""

from __future__ import annotations

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    observed_pytest_case_count,
    repair_progress,
)
from app.services.orchestration.diagnostics.signature_guard import (
    check_bounded_debug_repair_signature_contract,
)
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    replace_in_attempt_appended_test,
)
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

OTHER_WRONG = '    assert transfer({"B": []}, ["A", "B"], "A") == "nothing"\n'
OTHER_RIGHT = OTHER_WRONG.replace('== "nothing"', "is None")
TWO_WRONG = c4.WRONG_ADDED + "\n\ndef test_other():\n" + OTHER_WRONG


def test_a_converging_repair_may_be_followed_by_another(attempt):
    facts = attempt(
        c4._repair(c4.FIX),
        c4._repair(c4._replace(OTHER_WRONG, OTHER_RIGHT)),
        added=TWO_WRONG,
    )
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 2 and facts.executions == 1
    assert [run.exit for run in facts.pytest_runs[:3]] == [1, 1, 0]
    final = facts.pytest_runs[2].files[c4.TEST]
    assert final.startswith(c4.BASE_TEST) and OTHER_RIGHT in final
    assert facts.review["outcome"] == "hold_for_review"


def test_progress_is_measured_on_the_complete_output(attempt):
    """Many failures do not fit into the shortened output that is kept."""

    many = (
        "\n\nimport pytest\n\nLIMIT = 0\n\n\n"
        '@pytest.mark.parametrize("value", range(1, 90))\n'
        "def test_a_rather_long_name_for_one_of_many_failing_cases(value):\n"
        "    assert value <= LIMIT\n"
    )
    facts = attempt(
        c4._repair(c4._replace("LIMIT = 0", "LIMIT = 99")),
        c4._repair(c4._replace(OTHER_WRONG, OTHER_RIGHT)),
        added=c4.ADDED_TEST + many + "\n\ndef test_other():\n" + OTHER_WRONG,
    )
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 2


def test_the_second_repair_still_protects_the_original_tests(attempt):
    facts = attempt(
        c4._repair(c4.FIX),
        c4._repair(c4._replace(c4.BASE_ASSERT, "    assert True\n")),
        added=TWO_WRONG,
    )
    assert "protected_baseline_content" in facts.rejections
    assert all(c4.BASE_ASSERT in run.files[c4.TEST] for run in facts.pytest_runs)
    # P51-CORE-55: the first repair helped, so the change goes to review with
    # the test that still fails.
    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.review["outcome"] == "hold_for_review"
    behavior = facts.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == [f"{c4.TEST}::test_other"]


def test_a_repair_without_progress_is_the_last_one(attempt):
    unchanged_failure = c4._replace(c4.WRONG, c4.WRONG.replace('"C"', '"D"'))
    facts = attempt(c4._repair(unchanged_failure), c4._repair(c4.FIX), added=TWO_WRONG)
    assert facts.status is TaskStatus.FAILED
    assert len(facts.prompts) == 1


OTHER_TEST = "\n\ndef test_other():\n" + OTHER_WRONG


def test_a_test_that_keeps_failing_can_be_retired_for_review(attempt):
    facts = attempt(
        c4._repair(c4.FIX),
        c4._repair(c4._replace(OTHER_TEST, "")),
        added=TWO_WRONG,
    )
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    first, second = facts.prompts
    retirable = f"{c4.TEST}::test_other"
    assert "still fail after an earlier repair" not in first
    rule = second.split("still fail after an earlier repair:")[1]
    assert retirable in rule and "test_skips_eliminated" not in rule.split("- Work")[0]
    assert "## TASK\n" in second

    # The reviewer is told, and nothing is published without a decision.
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["retired_tests"] == [retirable]
    assert retirable in behavior["limitation"]


@pytest.mark.parametrize("created", [False, True])
def test_the_first_repair_cannot_remove_a_failing_test(attempt, created):
    path, plan, added = c4.TEST, c4._te412_shaped_plan(), TWO_WRONG
    if created:
        path = "tests/test_skip.py"
        plan[1]["expected_files"] = [path]
        content = "from pkg.tally import transfer\n" + TWO_WRONG
        plan[1]["ops"] = [{"op": "write_file", "path": path, "content": content}]
    facts = attempt(
        c4._repair(
            c4._replace(c4.WRONG, c4.RIGHT, path), c4._replace(OTHER_TEST, "", path)
        ),
        plan=plan,
        added=added,
    )
    c4._assert_refused(facts, "appended_test_structure_changed")


def test_a_correction_may_add_an_import_and_a_fixture_argument(attempt):
    header = "def test_skips_eliminated():\n"
    facts = attempt(
        c4._repair(
            c4._replace(
                header,
                "import json\n\n\ndef test_skips_eliminated(tmp_path):\n"
                '    assert json.loads("1") == 1 and tmp_path.is_dir()\n',
            ),
            c4.FIX,
        )
    )
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)


def test_exhaustion_says_when_only_added_tests_fail(attempt):
    unchanged_failure = c4._replace(c4.WRONG, c4.WRONG.replace('"C"', '"D"'))
    facts = attempt(c4._repair(unchanged_failure))
    assert facts.status is TaskStatus.FAILED
    assert "Only tests this attempt added still fail" in facts.error


BASE = b"import os\n\n\ndef test_base(tmp_path):\n    assert os.sep\n"
ADDED = b"\n\ndef test_a():\n    assert 1 == 2\n\n\ndef test_b():\n    assert 3 == 3\n"
A = "def test_a():\n    assert 1 == 2\n"


@pytest.mark.parametrize(
    ("old", "new", "retirable", "allowed"),
    [
        ("1 == 2", "1 == 1\n    assert 2 == 2", (), True),
        (A, "import json\n\n\n" + A.replace("2", "1"), (), True),
        (A, "def helper():\n    return 1\n\n\n" + A, (), True),
        (A, "", ("test_a",), True),
        (A, "", ("test_b",), False),
        (A, "def test_c():\n    assert 1 == 1\n", (), False),
        (ADDED.decode().strip(), "x = 1", ("test_a", "test_b"), False),
        (A, "import json as os\n\n\n" + A, (), False),
        (A, "from shutil import *\n\n\n" + A, (), False),
        (A, "def tmp_path():\n    return 1\n\n\n" + A, (), False),
        (A, "def setup_function():\n    pass\n\n\n" + A, (), False),
        (A, "@fixture(autouse=True)\ndef f():\n    pass\n\n\n" + A, (), False),
        (A, "os.sep = ''\n\n\n" + A, (), False),
    ],
)
def test_what_a_repair_may_change_in_added_tests(old, new, retirable, allowed):
    owned = AttemptAppendedTest(BASE, ADDED, frozenset(retirable))
    updated, rejection = replace_in_attempt_appended_test(
        owned, owned.content, c4._replace(old, new)
    )
    assert (rejection is None) is allowed, rejection
    assert updated.startswith(BASE) and (updated != owned.content) is allowed


def _run(tests: dict[str, str], *, passed: int = 3) -> str:
    blocks = "".join(
        f"____ {name} ____\n\n>       x\nE       {error}: boom\n\n"
        f"tests/t.py:{line}: {error}\n"
        for line, (name, error) in enumerate(tests.items(), 1)
    )
    names = "".join(f"FAILED tests/t.py::{name} - x\n" for name in tests)
    return (
        f"=== FAILURES ===\n{blocks}=== short test summary info ===\n{names}"
        f"{len(tests)} failed, {passed} passed in 0.10s"
    )


def test_what_counts_as_progress():
    blocked = repair_progress(_run({"a": "TypeError", "b": "TypeError"}))
    reached = repair_progress(_run({"a": "AssertionError", "b": "TypeError"}))
    fewer = repair_progress(_run({"b": "TypeError"}))
    other = repair_progress(_run({"c": "TypeError"}))
    broken = repair_progress(
        "=== ERRORS ===\nE   ImportError: x\nERROR tests/t.py\n1 error in 0.1s"
    )
    assert reached.improves_on(blocked) and not blocked.improves_on(reached)
    assert fewer.improves_on(reached) and not reached.improves_on(fewer)
    assert blocked.improves_on(broken) and not broken.improves_on(blocked)
    assert not blocked.improves_on(blocked) and not broken.improves_on(broken)
    assert not other.improves_on(fewer) and not fewer.improves_on(None)


def test_the_same_test_failing_further_down_is_progress():
    """P51-CORE-55: the code was corrected; a later line of that test is wrong."""

    def run(line):
        return repair_progress(
            f"=== FAILURES ===\n____ T.test_a ____\n\n>       x\nE       assert 1\n\n"
            f"tests/t.py:{line}: AssertionError\n=== short test summary info ===\n"
            "FAILED tests/t.py::T::test_a - x\n1 failed, 3 passed in 0.10s"
        )

    before, after = run(816), run(817)
    assert after.stopped_at == {"tests/t.py::T::test_a": 817}
    assert after.improves_on(before, {"src/a.py"})
    assert not before.improves_on(after, {"src/a.py"})
    assert not after.improves_on(after, {"src/a.py"})
    # Lines say nothing once the test file changed, or when that is not known.
    assert not after.improves_on(before, {"src/a.py", "tests/t.py"})
    assert not after.improves_on(before)
    stored = type(after).from_dict(after.to_dict())
    assert stored == after
    # Evidence recorded before this field existed.
    old = {key: value for key, value in after.to_dict().items() if key != "stopped_at"}
    assert not after.improves_on(type(after).from_dict(old), {"src/a.py"})


def test_totals_with_subtests_are_complete():
    def run(error):
        return _run({"a": error}).replace("3 passed", "502 passed, 158 subtests passed")

    broken, reached = map(repair_progress, map(run, ("AttributeError", "assert")))
    assert reached.improves_on(broken) and not broken.improves_on(reached)
    assert observed_pytest_case_count(run("assert")) == 503


def test_only_a_complete_failure_list_counts():
    text = _run({"a": "TypeError", "b": "TypeError"})
    assert repair_progress(text).failing == {"tests/t.py::a", "tests/t.py::b"}
    assert repair_progress(text.replace("2 failed", "5 failed")) is None
    assert repair_progress("3 passed in 0.1s") is None


def test_repair_may_correct_the_signature_of_a_function_the_attempt_added(tmp_path):
    before, current = tmp_path / "before", tmp_path / "current"
    original = "def load(path):\n    return path\n"
    for root, text in (
        (before, original),
        (current, original + "\n\ndef new(): ...\n"),
    ):
        root.mkdir()
        (root / "app.py").write_text(text, encoding="utf-8")

    def violations(old, new, change_set):
        found = check_bounded_debug_repair_signature_contract(
            project_dir=current,
            ops=[{"op": "replace_in_file", "path": "app.py", "old": old, "new": new}],
            change_set=change_set,
        )
        return [(item.qualified_name, item.violation_type) for item in found]

    known = {"snapshot_path": str(before)}
    added = ("def new(): ...", "def new(key): ...")
    assert violations(*added, known) == []
    assert violations(*added, None) == [("new", "signature_changed")]
    existing = ("def load(path):", "def load(path, mode):")
    assert violations(*existing, known) == [("load", "signature_changed")]
