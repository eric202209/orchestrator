"""Projects whose own tests already fail in the Sandbox."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models import TaskStatus
from app.services.orchestration.execution import baseline_comparison as bc
from app.tests.contained_outcomes import run_with_outcomes
from app.tests import test_p46c01_c2_candidate_diff_check as c2cand
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

# Fails in every environment without the command, whatever the candidate does.
OLD_FAILURE = (
    "\n\ndef test_command():\n"
    "    import subprocess\n\n"
    '    subprocess.run(["no-such-project-command"], check=True)\n'
)
OLD_TEST_ID = "tests/test_tally.py::test_command"


@pytest.fixture(autouse=True)
def fresh_cache():
    bc._CACHE.clear()


@pytest.fixture
def failing_project(monkeypatch):
    def seed(extra: str = OLD_FAILURE) -> None:
        monkeypatch.setattr(c2cand, "BASE_TEST", c4.BASE_TEST + extra)

    return seed


# --- The whole attempt --------------------------------------------------------


def test_a_correct_change_is_held_for_review_with_the_old_failure_named(
    attempt, failing_project
):
    failing_project()
    facts = attempt(added=c4.ADDED_TEST)

    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.prompts == [] and facts.executions == 1
    review = facts.review
    assert review["outcome"] == "hold_for_review"
    assert review["verification_insufficient"] is True
    behavior = review["task_behavior_verification"]
    assert behavior["failures_before_task"] == {"count": 1, "tests": [OLD_TEST_ID]}
    assert behavior["task_specific"] is False
    # Original and candidate for the Step and for Completion's own selection,
    # then the generated test on the original code.
    assert [run.files[c4.SOURCE] for run in facts.comparison_runs] == [
        *[c4.BASE_TALLY, c4.FIXED_TALLY] * 2,
        c4.BASE_TALLY,
    ]


def test_a_new_failure_is_repaired_without_the_old_one(attempt, failing_project):
    failing_project()
    facts = attempt(c4._repair(c4.FIX))

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    prompt = facts.prompts[0]
    assert "test_skips_eliminated" in prompt
    # Its source may be shown, its failure is not.
    assert "FileNotFoundError" not in prompt
    assert facts.review["outcome"] == "hold_for_review"


def test_an_own_test_that_stays_wrong_is_not_a_passed_check(attempt, failing_project):
    failing_project()
    other_wrong = c4._replace(c4.WRONG, c4.WRONG.replace('"C"', '"D"'))
    facts = attempt(c4._repair(other_wrong))

    c4.assert_left_to_review(facts)


def test_an_old_failure_of_the_changed_code_is_not_set_aside(attempt, failing_project):
    """The Task may be exactly about it."""

    failing_project(
        "\n\ndef test_old_defect():\n"
        '    piles = {"B": []}\n'
        '    transfer(piles, ["A", "B"], "A")\n'
        '    assert piles["B"] == "still wrong"\n'
    )
    facts = attempt({"output": "not json"}, added=c4.ADDED_TEST)

    assert facts.status is TaskStatus.FAILED
    assert "test_old_defect (AssertionError)" in facts.prompts[0]
    assert facts.review.get("outcome") != "hold_for_review"


def test_a_project_without_failures_needs_one_extra_run(attempt):
    facts = attempt(c4._repair(c4.FIX))

    assert facts.status is TaskStatus.DONE
    # The original project once, and the generated test on the original code.
    assert [run.files[c4.SOURCE] for run in facts.comparison_runs] == [
        c4.BASE_TALLY,
        c4.BASE_TALLY,
    ]
    assert "it passed then" in facts.prompts[0]


def test_an_added_test_broken_by_an_old_failure_is_judged_alone(
    attempt, failing_project
):
    """An old failure can break every test that runs after it."""

    failing_project(
        "\n\nimport pytest\n\n_BROKEN = []\n\n\n"
        "@pytest.fixture(autouse=True)\ndef output():\n"
        "    if _BROKEN:\n        raise OSError('Illegal seek')\n\n\n"
        "def test_command():\n    _BROKEN.append(1)\n    raise OSError('no terminal')\n"
    )
    facts = attempt(added=c4.ADDED_TEST)

    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.prompts == []
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["verification_insufficient"] is True


def test_a_wrong_change_behind_an_old_failure_is_still_repaired(
    attempt, failing_project
):
    failing_project(
        "\n\nimport pytest\n\n_BROKEN = []\n\n\n"
        "@pytest.fixture(autouse=True)\ndef output():\n"
        "    if _BROKEN:\n        raise OSError('Illegal seek')\n\n\n"
        "def test_command():\n    _BROKEN.append(1)\n    raise OSError('no terminal')\n"
    )
    facts = attempt({"output": "not json"})

    assert facts.review["verification_insufficient"] is True
    assert "OSError" not in facts.prompts[0].partition("FAILURES")[2][:600]


# --- The report ---------------------------------------------------------------


def _report(root: Path, content: str) -> tuple[int, str]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "test_it.py").write_text(content)
    return run_with_outcomes(root, ["--rootdir", str(root), "test_it.py"])


HEAD = "import pytest\n\n\ndef test_ok():\n    pass\n\n\n"


def test_report_covers_every_outcome_and_awkward_names(tmp_path):
    _code, output = _report(
        tmp_path,
        HEAD + '@pytest.mark.parametrize("v", ["a - b", "x y\\n", "::"])\n'
        "def test_p(v):\n    assert v == 1\n\n\n"
        "@pytest.fixture\ndef late():\n    yield\n    raise OSError('x')\n\n\n"
        "def test_teardown(late):\n    pass\n\n\n"
        "@pytest.mark.skip\ndef test_s():\n    pass\n\n\n"
        "@pytest.mark.xfail\ndef test_x():\n    assert 0\n",
    )
    report = bc.parse_report(output)
    assert report.passed == {"test_it.py::test_ok"}
    assert report.other == {"test_it.py::test_s", "test_it.py::test_x"}
    assert report.failures["test_it.py::test_teardown"] == {("ERROR", "OSError")}
    parametrized = [t for t in report.failures if "test_p[" in t]
    assert len(parametrized) == 3
    assert all(
        report.failures[t] == {("FAILED", "AssertionError")} for t in parametrized
    )


def test_a_cut_report_is_no_report(tmp_path):
    _code, output = _report(tmp_path, HEAD + "def test_f():\n    assert 0\n")
    assert bc.parse_report(output) is not None
    start = output.index("test-outcomes:")
    assert bc.parse_report(output[:start]) is None
    for end in range(start, len(output.rstrip())):
        assert bc.parse_report(output[:end]) is None
    # Two reports, or one after which pytest itself failed, establish nothing.
    assert bc.parse_report(output + output) is None
    assert bc.parse_report(f"{output}INTERNALERROR> KeyError: 'x'\n") is None
    assert bc.parse_report("test-outcomes:too-large\n") is None
    assert bc.parse_report("") is None


def _compare(tmp_path, before: str, after: str) -> bc.BaselineComparison:
    reports = [
        bc.parse_report(_report(tmp_path / name, HEAD + text)[1])
        for name, text in (("before", before), ("after", after))
    ]
    return bc.compare_reports(*reports)


OLD = "def test_old():\n    raise OSError('no terminal')\n"


@pytest.mark.parametrize(
    ("after", "accepted", "field"),
    [
        (OLD, True, "established"),
        (OLD + "\n\ndef test_new():\n    pass\n", True, "added_passed"),
        (OLD + "\n\ndef test_new():\n    assert 0\n", False, "new"),
        ("def test_old():\n    raise ValueError('other')\n", False, "new"),
        # A test may not disappear or stop running.
        ("", False, "not_run"),
        ("@pytest.mark.skip\n" + OLD, False, "not_run"),
    ],
)
def test_only_identical_old_failures_are_set_aside(tmp_path, after, accepted, field):
    comparison = _compare(tmp_path, OLD, after)
    assert comparison.no_regression is accepted
    assert getattr(comparison, field)


def test_a_resolved_failure_is_reported_beside_the_remaining_one(tmp_path):
    second = "\n\ndef test_second():\n    assert 0\n"
    fixed = second.replace("assert 0", "pass")
    comparison = _compare(tmp_path, OLD + second, OLD + fixed)
    assert comparison.resolved == ("test_it.py::test_second",)
    assert comparison.no_regression and comparison.relation == "changed_failures"


# --- Relevance ----------------------------------------------------------------

LIB = "def low():\n    return 1\n\n\ndef high():\n    return low()\n\n\ndef far():\n    return 3\n"
LIB_TESTS = (
    "import lib\nimport pytest\n\n\n"
    "@pytest.fixture\ndef made():\n    return lib.high()\n\n\n"
    "def test_direct():\n    assert lib.low() == 2\n\n\n"
    "def test_indirect():\n    assert lib.high() == 2\n\n\n"
    "def test_fixture(made):\n    assert made == 2\n\n\n"
    "class TestIt:\n    def test_far(self):\n        assert lib.far() == 2\n"
)


@pytest.mark.parametrize(
    ("task_text", "files", "expected"),
    [
        ("", {}, {"test_direct", "test_indirect", "test_fixture"}),
        (
            "Make test_far pass",
            {},
            {"test_direct", "test_indirect", "test_fixture", "TestIt::test_far"},
        ),
        # What cannot be read may concern every test.
        (
            "",
            {"broken.py": b"def ("},
            {"test_direct", "test_indirect", "test_fixture", "TestIt::test_far"},
        ),
    ],
)
def test_tests_that_may_reach_the_change_are_found(task_text, files, expected):
    before = {"lib.py": LIB.encode(), "test_lib.py": LIB_TESTS.encode()}
    after = {**before, "lib.py": LIB.replace("return 1", "return 5").encode(), **files}
    names = ("test_direct", "test_indirect", "test_fixture", "TestIt::test_far")
    reached = bc.tests_reaching_changes(
        before, after, [f"test_lib.py::{name}" for name in names], task_text=task_text
    )
    assert reached == {f"test_lib.py::{name}" for name in expected}
