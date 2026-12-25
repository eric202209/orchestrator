"""P48-ARCH-05-R1: baseline verification evidence reaches Debug Repair.

The baseline admission record (P47-CORE-22) is produced by Planning, bound to
its TaskExecution and accepted Plan identity. The comparison of a failed run
with the original project (``baseline_comparison``) is shown to Debug Repair and
never changes the failure class or eligibility.
"""

from __future__ import annotations

import pytest

from app.services.orchestration.diagnostics.debug_feedback import (
    ELIGIBLE_DEBUG_FAILURE_CLASSES,
    accepted_baseline_admission,
    build_bounded_debug_repair_prompt_with_metadata,
    build_debug_feedback_envelope,
    observed_pytest_failures,
)
from app.services.orchestration.phases import planning_verification as pv
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.tests import test_p44_core01_typed_refusal_routing as core01
from app.tests import test_p47_core22_baseline_verification_admission as core22

c2_route = core22.c2_route
PYTEST = core01.PYTEST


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


COMPARISON = {
    "relation": "same_failures",
    "failures": [["tests/test_demo.py", "test_value", "AssertionError"]],
}


def _envelope(**overrides):
    return build_debug_feedback_envelope(
        task_execution_id=7,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=PYTEST,
        return_code=1,
        stdout=SAME,
        **overrides,
    )


@pytest.mark.parametrize("comparison", [None, COMPARISON])
def test_attribution_keeps_class_and_eligibility(comparison):
    envelope = _envelope(baseline_comparison=comparison)
    assert envelope.failure_class == "pytest_failure"
    assert envelope.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES
    assert envelope.to_dict().get("baseline_comparison") == comparison
    prompt = build_bounded_debug_repair_prompt_with_metadata(
        envelope, step_owns_verification=True
    ).prompt
    assert ("test_demo.py::test_value (AssertionError)" in prompt) is bool(comparison)
    assert ("it does not make the check optional" in prompt) is bool(comparison)


def test_a_refused_verification_gets_no_comparison():
    envelope = _envelope(
        verification_refusal={"refusal_class": "runtime_admission"},
        baseline_comparison=COMPARISON,
    )
    assert envelope.baseline_comparison is None
