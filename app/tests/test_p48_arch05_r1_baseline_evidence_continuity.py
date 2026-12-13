"""P48-ARCH-05-R1: baseline verification evidence reaches Debug Repair.

The baseline admission record (P47-CORE-22) is produced by Planning, bound to
its TaskExecution and accepted Plan identity, compared by the failure
attribution owner (``debug_feedback``) and shown to the existing Debug Repair
prompt. It never changes the failure class, eligibility or the verdict.
Provider-free: the loop tests use the CORE-01 Gateway double and the scripted
Debug Repair runtime.
"""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

import pytest

from app.services.orchestration.diagnostics.debug_feedback import (
    ELIGIBLE_DEBUG_FAILURE_CLASSES,
    accepted_baseline_admission,
    build_bounded_debug_repair_prompt_with_metadata,
    build_debug_feedback_envelope,
    compare_with_baseline,
    observed_pytest_failures,
)
from app.services.orchestration.phases import planning_verification as pv
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.tests import test_p44_core01_typed_refusal_routing as core01
from app.tests import test_p47_core22_baseline_verification_admission as core22

c2_env, c2_route = core01.c2_env, core22.c2_route
PYTEST = core01.PYTEST
FIXTURES = Path(__file__).parent / "fixtures" / "p48_arch05_r1"
CASE_B_COMMAND = "python -m pytest -q tests"


def _out(
    *failures: tuple[str, str], passed: int = 0, path: str = "tests/test_demo.py"
) -> str:
    """Pytest ``-q`` output with one failure block per ``(test, E line)``."""

    lines = ["." * passed + "F" * len(failures)]
    if failures:
        lines.append("=" * 20 + " FAILURES " + "=" * 20)
    for test, error in failures:
        lines += [
            f"{'_' * 10} {test} {'_' * 10}",
            "",
            f"    def {test}():",
            ">       raise_it()",
            f"E       {error}",
            "",
            f"{path}:5: Error",
        ]
    totals = ", ".join(
        part
        for part in (
            f"{len(failures)} failed" if failures else "",
            f"{passed} passed" if passed else "",
        )
        if part
    )
    lines.append(f"{totals} in 0.01s")
    return "\n".join(lines)


SAME = _out(("test_value", "AssertionError: assert 3 == 1"), passed=4)


def _record(command: str, output: str, *, outcome="tests_failed", exit_code=1):
    entry = {
        "command": command,
        "step_numbers": [1],
        "outcome": outcome,
        "cause": f"exit_{exit_code}",
        "exit_code": exit_code,
        "excerpt": "",
        "reused": False,
        **observed_pytest_failures(output),
    }
    return {
        "status": "checked",
        "reason": None,
        "commands": [entry],
        "unusable": [],
        "gateway_executions": 1,
        "snapshot_sha256": "a" * 64,
    }


def _bind(ctx, record, **overrides):
    """Place ``record`` in the accepted Plan verdict, bound to this attempt."""

    record = {
        **record,
        "task_execution_id": ctx.task_execution_id,
        "accepted_plan_identity": accepted_plan_identity(ctx.orchestration_state.plan),
        **overrides,
    }
    ctx.orchestration_state.last_plan_validation = {
        "stage": "plan",
        "status": "accepted",
        "details": {"baseline_verification_admission": record},
    }


# --- Producer ---------------------------------------------------------------


def test_admission_records_observed_failures_and_its_binding(
    tmp_path, monkeypatch, c2_route
):
    gateway = core22._install_gateway(monkeypatch, {core22.FOCUSED_COMMAND: (1, SAME)})
    root = core22._workspace(tmp_path / "six")
    plan = core22._corrected_plan()
    record = pv.admit_baseline_verification(
        core22._admission_ctx(root, task_execution_id=901), plan, results_cache={}
    )
    assert record["task_execution_id"] == 901
    assert record["accepted_plan_identity"] == accepted_plan_identity(plan)
    entry = record["commands"][0]
    assert (entry["outcome"], entry["cause"]) == ("tests_failed", "exit_1")
    assert (
        entry["failures"]
        == [
            {
                "file": "tests/test_demo.py",
                "test": "test_value",
                "error": "AssertionError",
            }
        ]
        and entry["failure_count"] == 1
    )
    assert record["unusable"] == [] and len(gateway.calls) == 1


# --- Comparison semantics -----------------------------------------------------


def _compare(baseline_output, candidate_output, **kwargs):
    return compare_with_baseline(
        _record(PYTEST, baseline_output, **kwargs),
        failed_command=PYTEST,
        output=candidate_output,
    )


def test_comparable_pre_existing_failure_is_attributed():
    result = _compare(SAME, SAME.replace("0.01s", "0.30s"))
    assert result["relation"] == "same_failures"
    assert result["failures"] == [
        ["tests/test_demo.py", "test_value", "AssertionError"]
    ]


def test_same_test_name_in_another_file_is_not_the_same_failure():
    """P48-ARCH-06: name and exception type alone are not a failure identity."""

    candidate = _out(
        ("test_value", "AssertionError: assert 3 == 1"),
        passed=4,
        path="tests/other/test_demo.py",
    )
    result = _compare(SAME, candidate)
    assert result["relation"] == "changed_failures"
    assert result["new"] == [
        ["tests/other/test_demo.py", "test_value", "AssertionError"]
    ]
    assert result["resolved"] == [
        ["tests/test_demo.py", "test_value", "AssertionError"]
    ]


def test_a_record_without_failure_files_is_indeterminate():
    """A baseline observed without file identity cannot support "same"."""

    record = _record(PYTEST, SAME)
    for item in record["commands"][0]["failures"]:
        item.pop("file")
    result = compare_with_baseline(record, failed_command=PYTEST, output=SAME)
    assert result["relation"] == "indeterminate"


def test_new_regression_is_not_concealed_by_a_baseline_failure():
    candidate = _out(
        ("test_value", "AssertionError: assert 3 == 1"),
        ("test_other", "KeyError: 'x'"),
        passed=3,
    )
    result = _compare(SAME, candidate)
    assert result["relation"] == "changed_failures"
    assert result["new"] == [["tests/test_demo.py", "test_other", "KeyError"]]
    assert result["resolved"] == []


@pytest.mark.parametrize(
    "candidate",
    [
        _out(("test_other", "AssertionError: assert 3 == 1"), passed=4),
        _out(("test_value", "TypeError: bad operand"), passed=4),
    ],
    ids=["other_test", "other_exception"],
)
def test_same_exit_code_with_different_failures_is_not_equivalent(candidate):
    assert _compare(SAME, candidate)["relation"] == "changed_failures"


def test_exit_code_change_is_not_equivalent():
    result = compare_with_baseline(
        _record(PYTEST, SAME), failed_command=PYTEST, output=SAME, return_code=2
    )
    assert result["relation"] == "changed_failures"


def test_baseline_pass_then_candidate_failure():
    result = _compare("5 passed in 0.01s", SAME, outcome="passed", exit_code=0)
    assert result["relation"] == "baseline_passed"


def test_baseline_failure_then_candidate_pass():
    assert _compare(SAME, "5 passed in 0.01s")["relation"] == "candidate_passed"


@pytest.mark.parametrize(
    "baseline, candidate",
    [
        # Candidate output cut before pytest's totals.
        (SAME, SAME.rsplit("\n", 1)[0]),
        # Baseline record from before R1: no observed failures.
        ("", SAME),
        # More failures reported than captured.
        (SAME, SAME.replace("1 failed", "2 failed")),
        # Unparsable candidate output.
        (SAME, "Traceback (most recent call last):\nboom"),
    ],
    ids=["candidate_cut", "baseline_unobserved", "count_mismatch", "unparsable"],
)
def test_missing_truncated_or_ambiguous_evidence_is_indeterminate(baseline, candidate):
    assert _compare(baseline, candidate)["relation"] == "indeterminate"


@pytest.mark.parametrize(
    "outcome", ["deferred_until_mutation", "not_checked", "indeterminate"]
)
def test_no_baseline_result_is_not_comparable(outcome):
    result = _compare("", SAME, outcome=outcome)
    assert result["relation"] == "no_comparable_baseline"


def test_a_different_command_has_no_comparison():
    assert (
        compare_with_baseline(
            _record("python -m pytest -q tests", SAME),
            failed_command=PYTEST,
            output=SAME,
        )
        is None
    )


# --- Binding: stale or unrelated evidence is never used ----------------------


class _State:
    plan = [{"step_number": 1, "verification": PYTEST}]

    def __init__(self, verdict):
        self.last_plan_validation = verdict


def _verdict(record, status="accepted"):
    return {"status": status, "details": {"baseline_verification_admission": record}}


def _bound(**overrides):
    return {
        **_record(PYTEST, SAME),
        "task_execution_id": 7,
        "accepted_plan_identity": accepted_plan_identity(_State.plan),
        **overrides,
    }


@pytest.mark.parametrize(
    "verdict",
    [
        _verdict(_bound(task_execution_id=6)),  # another attempt
        _verdict(_bound(accepted_plan_identity="0" * 64)),  # another Plan
        _verdict(_bound(status="refused")),  # not checked
        _verdict(_bound(), status="rejected"),  # Plan not accepted
        _verdict({k: v for k, v in _bound().items() if k != "task_execution_id"}),
        None,
    ],
    ids=["attempt", "plan", "unchecked", "rejected", "unbound", "absent"],
)
def test_stale_or_unrelated_evidence_is_not_reused(verdict):
    state = _State(verdict)
    identity = accepted_plan_identity(state.plan)
    assert (
        accepted_baseline_admission(
            state, task_execution_id=7, accepted_plan_identity=identity
        )
        is None
    )


def test_bound_evidence_is_returned():
    state = _State(_verdict(_bound()))
    identity = accepted_plan_identity(state.plan)
    assert accepted_baseline_admission(
        state, task_execution_id=7, accepted_plan_identity=identity
    )


# --- The attribution never changes class or eligibility ----------------------


@pytest.mark.parametrize("record", [None, _record(PYTEST, SAME)])
def test_attribution_keeps_class_and_eligibility(record):
    envelope = build_debug_feedback_envelope(
        task_execution_id=7,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=PYTEST,
        return_code=1,
        stdout=SAME,
        baseline_admission=record,
    )
    assert envelope.failure_class == "pytest_failure"
    assert envelope.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES
    assert ("baseline_comparison" in envelope.to_dict()) is (record is not None)


def test_a_refused_verification_gets_no_comparison():
    envelope = build_debug_feedback_envelope(
        task_execution_id=7,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=PYTEST,
        stdout=SAME,
        verification_refusal={"refusal_class": "runtime_admission"},
        baseline_admission=_record(PYTEST, SAME),
    )
    assert envelope.baseline_comparison is None


# --- The actual repair decision in execute_step_loop -------------------------


def _loop_with_baseline(db_session, tmp_path, monkeypatch, debug_responses, record):
    ctx, _, runtime, debug_runtime, _, project_dir = core01._loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=debug_responses,
    )
    if record is not None:
        _bind(ctx, record)
    return ctx, runtime, debug_runtime, project_dir


@pytest.mark.parametrize("with_baseline", [True, False])
def test_baseline_evidence_reaches_debug_repair_and_repair_stays_possible(
    db_session, tmp_path, monkeypatch, c2_env, with_baseline
):
    """A pre-existing failure the Task must fix is still repaired."""

    gateway = core01._gateway(
        monkeypatch,
        [
            core01._result("EXECUTION_FAILED", 1, SAME),
            core01._result("SUCCESS", 0, "5 passed in 0.01s"),
        ],
    )
    ctx, runtime, debug_runtime, project_dir = _loop_with_baseline(
        db_session,
        tmp_path,
        monkeypatch,
        [core01._ops_fix(PYTEST)],
        _record(PYTEST, SAME) if with_baseline else None,
    )
    result = core01._run(ctx)

    assert result["status"] == "completed", result
    assert (project_dir / "src" / "demo.py").read_text() == "VALUE = 1\n"
    # No provider request is added or removed: one repair request either way.
    assert len(debug_runtime.prompts) == 1 and runtime.prompts == []
    assert len(gateway.calls) == 2
    prompt = debug_runtime.prompts[0]
    assert ("Baseline comparison" in prompt) is with_baseline
    if with_baseline:
        assert "same failing tests and exception types" in prompt
        assert "test_value (AssertionError)" in prompt
        assert "it does not make the check optional" in prompt


def test_comparable_failure_never_establishes_delivery(
    db_session, tmp_path, monkeypatch, c2_env
):
    core01._gateway(monkeypatch, [core01._result("EXECUTION_FAILED", 1, SAME)])
    ctx, _runtime, debug_runtime, _ = _loop_with_baseline(
        db_session,
        tmp_path,
        monkeypatch,
        [{"output": "not json"}],
        _record(PYTEST, SAME),
    )
    result = core01._run(ctx)
    assert result["status"] == "failed"
    assert len(debug_runtime.prompts) == 1
    assert "Baseline comparison" in debug_runtime.prompts[0]


def test_stale_attempt_evidence_does_not_reach_the_prompt(
    db_session, tmp_path, monkeypatch, c2_env
):
    core01._gateway(monkeypatch, [core01._result("EXECUTION_FAILED", 1, SAME)])
    ctx, _runtime, debug_runtime, _ = _loop_with_baseline(
        db_session,
        tmp_path,
        monkeypatch,
        [{"output": "not json"}],
        None,
    )
    _bind(ctx, _record(PYTEST, SAME), task_execution_id=ctx.task_execution_id + 1)
    core01._run(ctx)
    assert "Baseline comparison" not in debug_runtime.prompts[0]


def test_successful_candidate_verification_is_unchanged(
    db_session, tmp_path, monkeypatch, c2_env
):
    core01._gateway(monkeypatch, [core01._result("SUCCESS", 0, "5 passed in 0.01s")])
    ctx, runtime, debug_runtime, _ = _loop_with_baseline(
        db_session, tmp_path, monkeypatch, [], _record(PYTEST, SAME)
    )
    assert core01._run(ctx)["status"] == "completed"
    assert debug_runtime.prompts == [] and runtime.prompts == []


# --- VERIFY-01 Case B replay (vendored, sha-pinned) ---------------------------

PINS = {
    # Retained candidate verification output (TE 472, bounded_output; with
    # its final newline it is the retained stdout_sha256 df7ba83f...).
    "case_b_candidate_output.txt": (
        "97a4780857ef24e0dd15a40401fdb2a98e8b1f6ac84bfac91e6ee6bb1f226100"
    ),
    # Retained baseline admission record (log entry 56696).
    "case_b_admission.json": (
        "09ef8a1e3cca505b68e096f67d0a75eac8e149d8ff49c226bc5d9de858c5b999"
    ),
    # Reproduced, not retained: the entering bootstrap over the unchanged
    # snapshot (02fdf141...) in an interpreter without click (ARCH-05-R1).
    "case_b_baseline_reproduced.txt": (
        "fdb724f21498985929abd78ee8adf499a83238ebe645afbc773ef5eb19ef16cd"
    ),
}


def _fixture(name: str) -> str:
    data = (FIXTURES / name).read_bytes()
    assert sha256(data).hexdigest() == PINS[name]
    return data.decode("utf-8")


def _case_b_envelope(admission):
    return build_debug_feedback_envelope(
        task_execution_id=472,
        task_id=376,
        step_index=2,
        failure_phase="execution",
        failed_command=CASE_B_COMMAND,
        return_code=None,  # as retained
        stdout=_fixture("case_b_candidate_output.txt"),
        stderr=_fixture("case_b_candidate_output.txt"),
        baseline_admission=admission,
    )


def test_case_b_retained_record_supports_no_certainty():
    """The retained record never observed which tests failed."""

    admission = json.loads(_fixture("case_b_admission.json"))
    envelope = _case_b_envelope(admission)
    assert envelope.baseline_comparison["relation"] == "indeterminate"
    assert envelope.failure_class == "pytest_failure"


def test_case_b_with_observed_baseline_is_the_same_failure_and_still_repairable():
    admission = json.loads(_fixture("case_b_admission.json"))
    admission["commands"][0].update(
        observed_pytest_failures(_fixture("case_b_baseline_reproduced.txt"))
    )
    envelope = _case_b_envelope(admission)
    assert envelope.baseline_comparison["relation"] == "same_failures"
    assert envelope.baseline_comparison["failures"] == [
        ["tests/test_imports.py", "test_light_imports", "json.decoder.JSONDecodeError"]
    ]
    assert envelope.eligible_for_debug_repair

    before = build_bounded_debug_repair_prompt_with_metadata(
        replace(envelope, baseline_comparison=None), step_owns_verification=True
    ).prompt
    after = build_bounded_debug_repair_prompt_with_metadata(
        envelope, step_owns_verification=True
    ).prompt
    assert "Baseline comparison" not in before
    assert (
        "tests/test_imports.py::test_light_imports (json.decoder.JSONDecodeError)"
        in after
        and len(after) - len(before) < 400
    )
