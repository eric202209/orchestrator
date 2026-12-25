"""One reading of pytest's result, whatever the size or setup of a project."""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    ELIGIBLE_DEBUG_FAILURE_CLASSES,
    build_debug_feedback_envelope,
    pytest_totals,
)
from app.services.orchestration.execution import baseline_comparison as bc
from app.services.orchestration.execution import runtime, sandbox_gateway
from app.services.orchestration.execution.sandbox_dependencies import (
    _imported_names,
    runner_option_override,
)
from app.services.orchestration.planning.source_materialization import (
    python_symbol_definitions,
)
from app.services.orchestration.state.persistence import (
    restore_step_result,
    serialize_step_result,
)
from app.services.orchestration.prompt_templates import StepResult
from app.services.orchestration.validation.validator import (
    _explicit_task_scope_paths,
    _task_behavior_verification_continuity,
)
from app.tests import test_p46c01_c2_candidate_diff_check as c2cand
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

DOTS = "".join(f"{'.' * 72} [{n:3d}%]\n" for n in range(1, 95))
SLOW = "tests/test_speed.py::Speed::test_linear"
FAILURE = (
    "=================================== FAILURES ===================\n"
    "____________________ Speed.test_linear ____________________\n"
    "tests/test_speed.py:5: in test_linear\n    self.assertLess(5, 3)\n"
    "E   AssertionError: 5 not less than 3\n"
    "=========================== short test summary info ============\n"
    f"FAILED {SLOW} - AssertionError: 5 not less than 3\n"
    "1 failed, 6800 passed, 158 subtests passed in 3.39s\n"
)
REPEATED = "6801 passed, 158 subtests passed in 3.21s\n"


def test_a_failure_after_a_long_run_of_passes_is_a_test_failure():
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command="python -m pytest -q tests",
        stdout=DOTS + FAILURE,
        stderr=DOTS + FAILURE,
    )
    assert "failed" not in envelope.stdout_excerpt.lower()
    assert envelope.failure_class == "pytest_failure"
    assert envelope.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES


@pytest.mark.parametrize(
    "line, totals",
    [
        ("==== 1 failed, 2 passed in 0.1s ====", {"failed": 1, "passed": 2}),
        ("2 errors in 1.00s", {"error": 2}),
        ("3 passed, 9 subtests passed in 2s", {"passed": 3, "subtests passed": 9}),
        ("3 passed", None),
    ],
)
def test_the_closing_line_is_read_in_one_place(line, totals):
    assert pytest_totals(f"collected 3 items\n{line}\n") == totals


@pytest.fixture
def contained(tmp_path, monkeypatch):
    original, candidate = tmp_path / "original", tmp_path / "candidate"
    for root in (original, candidate):
        (root / "tests").mkdir(parents=True)
        (root / "tests/test_speed.py").write_text("SPEED = 1\n")
    (candidate / "tests/test_new.py").write_text("NEW = 1\n")
    monkeypatch.setattr(
        runtime, "pre_run_baseline", lambda *_a: {"snapshot_path": str(original)}
    )
    state = SimpleNamespace(repeat=(0, REPEATED), runs=[], candidate=candidate)

    def run(_context, _tool, args, place, _timeout, **_kwargs):
        state.runs.append((place.name, args[0]))
        return (0, "1 passed in 0.1s") if place == original else state.repeat

    monkeypatch.setattr(sandbox_gateway, "run_contained_tool", run)
    bc._CACHE.clear()

    def compare(output=FAILURE):
        return bc.compare_with_original_project(
            sandbox_gateway.SandboxExecutionContext(
                db=None,
                task_execution_id=1,
                session_id=1,
                task_id=1,
                session_instance_id=None,
            ),
            project_dir=candidate,
            pytest_args=["-q", "tests"],
            output=output,
        )

    state.compare = compare
    return state


def test_a_failure_that_passes_when_repeated_is_an_inconsistent_result(contained):
    result = contained.compare()
    assert result.may_continue and result.unsteady == (SLOW,)
    assert not result.no_regression  # it did fail, and not before the Task
    assert "changed code may be the cause" in bc.describe_established(result)
    # The same command, not another selection of tests.
    assert contained.runs == [("original", "-vv"), ("candidate", "-q")]


@pytest.mark.parametrize(
    "repeat",
    [
        (1, FAILURE),
        (0, "6800 passed, 1 skipped, 158 subtests passed in 3.21s\n"),
        (0, "6800 passed, 158 subtests passed in 3.21s\n"),
        (0, "no result"),
    ],
)
def test_a_failure_that_did_not_become_a_pass_counts(contained, repeat):
    contained.repeat = repeat
    assert not contained.compare().may_continue


def test_a_later_pass_does_not_settle_what_a_step_left_open(contained):
    """Also when explicit acceptance passes, and after a checkpoint."""

    step = StepResult(1, "success", baseline_comparison=contained.compare().to_dict())
    kept = restore_step_result(serialize_step_result(step))
    behavior = _task_behavior_verification_continuity(
        requirement_present=True,
        candidate_source_mutation=True,
        applicable_command_quality="regression_test",
        observed_scope=["pkg/a.py"],
        pre_existing_tests=["tests/test_speed.py"],
        baseline_transition=None,
        candidate_checks=None,
        task_acceptance={
            "admitted": ["pytest"],
            "results": [{"outcome": "passed", "executed": True, "returncode": 0}],
        },
        step_verification_results=[
            {"status": kept.status, "baseline_comparison": kept.baseline_comparison}
        ],
    )
    assert behavior["status"] == "explicit_acceptance_passed"
    assert behavior["unsteady_tests"] == [SLOW]
    assert "failures_before_task" not in behavior


def test_a_result_only_a_step_saw_changing_reaches_the_review(
    attempt, tmp_path, monkeypatch
):
    seen = tmp_path / "seen"
    unsteady = (
        "from pathlib import Path\n\nfrom pkg.tally import transfer\n\n\n"
        "def test_other():\n"
        '    piles = {"B": []}\n'
        '    transfer(piles, ["A", "C", "B"], "A")\n'
        f"    seen = Path({str(seen)!r})\n"
        "    first = not seen.exists()\n"
        '    if piles["B"]:  # only with the change\n'
        "        seen.touch()\n"
        "        assert not first\n"
    )
    git = c2cand._git

    def seeded(root, *args):
        if args[0] == "init":
            (root / "tests" / "test_other.py").write_text(unsteady)
        return git(root, *args)

    monkeypatch.setattr(c2cand, "_git", seeded)
    bc._CACHE.clear()
    facts = attempt(added=c4.ADDED_TEST)

    assert seen.exists()
    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.prompts == []
    assert [run.exit for run in facts.pytest_runs][:2] == [1, 0]
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["unsteady_tests"] == ["tests/test_other.py::test_other"]


def test_a_failure_in_a_changed_test_file_is_not_repeated(contained):
    (contained.candidate / "tests/test_speed.py").write_text("SPEED = 2\n")
    assert not contained.compare().may_continue
    assert contained.runs == [("original", "-vv")]


def test_an_incomplete_list_of_failures_is_not_repeated(contained):
    assert not contained.compare(FAILURE.replace("1 failed", "2 failed")).may_continue
    assert contained.runs == [("original", "-vv")]


def test_report_files_are_not_written_into_the_read_only_project():
    text = b"[pytest]\naddopts = -ra --junitxml=junit.xml --log-file run.log --strict\n"
    entry = {"path": "pytest.ini", "content": base64.b64encode(text).decode()}
    assert runner_option_override([entry]) == ["--override-ini=addopts=-ra --strict"]


def test_a_stub_file_is_read_like_the_module_it_describes():
    stub = b"def other() -> int: ...\n\ndef locate(\n    n: int = ...,\n) -> int: ...\n"
    region = python_symbol_definitions("pkg/more.pyi", stub)["locate"][0]
    assert (region.start_line, region.end_line) == (3, 5)


@pytest.mark.parametrize(
    "text, scope",
    [
        ("Add a keyword-only argument to locate in pkg/more.py.", set()),
        ("Keep the read-only view in pkg/more.py.", set()),
        ("Change only pkg/more.py.", {"pkg/more.py"}),
        ("Only pkg/more.py may change.", {"pkg/more.py"}),
    ],
)
def test_only_the_word_only_limits_the_scope(text, scope):
    assert _explicit_task_scope_paths(text) == scope


def test_time_zone_data_comes_with_the_module_that_reads_it():
    assert _imported_names(b"from zoneinfo import ZoneInfo\n") == {"zoneinfo", "tzdata"}
    assert "tzdata" not in _imported_names(b"import datetime\n")
