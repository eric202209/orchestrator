"""A second Debug Repair is admitted only while the failing tests shrink."""

from __future__ import annotations

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import failing_test_ids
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


def test_the_second_repair_still_protects_the_original_tests(attempt):
    facts = attempt(
        c4._repair(c4.FIX),
        c4._repair(c4._replace(c4.BASE_ASSERT, "    assert True\n")),
        added=TWO_WRONG,
    )
    assert facts.status is TaskStatus.FAILED
    assert "protected_baseline_content" in facts.rejections


def test_a_repair_without_progress_is_the_last_one(attempt):
    unchanged_failure = c4._replace(c4.WRONG, c4.WRONG.replace('"C"', '"D"'))
    facts = attempt(c4._repair(unchanged_failure), c4._repair(c4.FIX), added=TWO_WRONG)
    assert facts.status is TaskStatus.FAILED
    assert len(facts.prompts) == 1


def test_partial_failure_lists_are_no_evidence_of_progress():
    complete = "FAILED t.py::a - x\nFAILED t.py::b - y\n2 failed, 3 passed in 0.1s"
    assert failing_test_ids(complete) == {"t.py::a", "t.py::b"}
    assert failing_test_ids(complete.replace("2 failed", "5 failed")) == frozenset()
    assert failing_test_ids("3 passed in 0.1s") == frozenset()
