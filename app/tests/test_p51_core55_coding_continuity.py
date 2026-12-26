"""A right change is not lost because the attempt's own test is wrong.

The lifecycle tests run the production Worker with real pytest behind the
strict Launcher; only the repair answers are scripted.
"""

from __future__ import annotations

import json

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    parse_bounded_debug_repair_output_strict,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    explicit_test_writing_requirement,
)
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

WRONG_LINE = '    assert transfer({"B": []}, ["A", "B"], "A") == "nothing"\n'
WRONG_TEST = "\n\ndef test_wrong():\n" + WRONG_LINE
WRONG_ID = f"{c4.TEST}::test_wrong"
# One added test shows the change, one expects something the Task never said.
ONE_WRONG = c4.ADDED_TEST + WRONG_TEST
UNREADABLE = {"output": "I could not find a correction."}


def _assert_left_to_review(facts, source: str = c4.FIXED_TALLY) -> None:
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.executions == 1
    last = facts.pytest_runs[-1].files
    assert last[c4.SOURCE] == source
    # The failing test is still there, and named as failing.
    assert last[c4.TEST] == c4.BASE_TEST + ONE_WRONG
    assert facts.disposition == "captured"
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["publication_eligible"] is False
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "generated_tests_failing"
    assert behavior["own_failing_tests"] == [WRONG_ID]
    assert "may be wrong" in behavior["limitation"]


@pytest.mark.parametrize(
    "answer",
    [
        UNREADABLE,
        c4._repair(c4._replace(c4.BASE_ASSERT, "    assert True\n")),
        c4._repair(c4._replace(WRONG_TEST, "")),
    ],
    ids=["unreadable", "original_test", "removes_the_test"],
)
def test_a_refused_repair_does_not_cost_the_change(attempt, answer):
    facts = attempt(answer, added=ONE_WRONG)
    assert len(facts.prompts) == 1 and facts.rejections[0]
    _assert_left_to_review(facts)


def test_the_change_from_before_a_useless_repair_is_kept(attempt):
    spoiled = c4._replace("def transfer", "SPOILED = 1\n\n\ndef transfer", c4.SOURCE)
    facts = attempt(c4._repair(spoiled), added=ONE_WRONG)
    assert "SPOILED" in facts.pytest_runs[1].files[c4.SOURCE]
    _assert_left_to_review(facts)


def test_a_broken_original_test_still_ends_the_attempt(attempt):
    plan = c4._te412_shaped_plan()
    operation = plan[0]["ops"][0]
    broken = operation["new"].replace("position + 1", "position + 2")
    assert broken != operation["new"]
    operation["new"] = broken
    facts = attempt(UNREADABLE, plan=plan, added=ONE_WRONG)
    assert facts.status is TaskStatus.FAILED
    assert facts.review.get("outcome") != "hold_for_review"


def test_without_one_passing_added_test_nothing_speaks_for_the_change(attempt):
    facts = attempt(UNREADABLE, added=WRONG_TEST)
    assert facts.status is TaskStatus.FAILED
    assert facts.review.get("outcome") != "hold_for_review"


ANSWER = json.dumps(
    [
        {
            "diagnosis": "The list [1] is read twice.",
            "repair_type": "ops_fix",
            "ops": [
                {"op": "replace_in_file", "path": "src/a.py", "old": "x", "new": "y"}
            ],
        }
    ]
)


@pytest.mark.parametrize(
    ("text", "read"),
    [
        (ANSWER, True),
        (f"Checking how span [a, b) works.{ANSWER}", True),
        (f"```json\n{ANSWER}\n```\nDone.", True),
        (f"{ANSWER}\n{ANSWER}", False),
        (f"Either {ANSWER} or {ANSWER}", False),
        (f"Fix: {ANSWER[:-2]}", False),
        ("Nothing to do.", False),
    ],
)
def test_one_repair_with_a_sentence_around_it_is_read(text, read):
    result = parse_bounded_debug_repair_output_strict(
        text, source_edit_context=True, accepted_verification="python -m pytest -q"
    )
    assert (result.payload is not None) is read
    assert read or result.rejection_reason == "json_parse_failed"


@pytest.mark.parametrize(
    ("text", "required"),
    [
        ("Add a docstring in the usual style and tests to tests/test_a.py.", True),
        ("Add types, a line in CHANGELOG and tests to testing/test_ini.py.", True),
        ("Add an example to both docstrings and tests to glom/test/test_g.py.", True),
        ("Do not add a helper and tests to tests/test_a.py.", False),
        ("Add support for fixtures and tests in nested folders.", False),
        ("Update the docstring and tests in tests/test_a.py.", False),
        ("Add a flag, and run the tests in tests/test_a.py.", False),
    ],
)
def test_tests_named_later_in_a_list_are_required_too(text, required):
    assert explicit_test_writing_requirement(text).required is required
