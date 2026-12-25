"""P50-ARCH-01 — step identity is Engine-owned across Planning Repair.

The Plan contract makes ``step_number`` optional and array order authoritative.
The rejected Plan kept for repair arbitration was the raw provider Plan, so a
Plan that omitted the optional field lost its step identity and a preserved
verification check was reported as removed (P49-VERIFY-23).

Provider-free: the real Planning flow runs with scripted provider seams.
"""

from __future__ import annotations

import copy

import pytest

from app.tests.test_p47_core14_plan_target_evidence import (  # noqa: F401
    INVENTED_OLD,
    NEW_REF,
    OLD_REF,
    TARGET,
    _flow,
    _run,
)

CHECK = f"python -m py_compile {TARGET}"
OTHER_CHECK = "python -m py_compile pkg/filler.py"
REMOVED = "planning_repair_verification_obligation_removed"


def _steps(old: str, *checks: str | None) -> list[dict]:
    """One edit step followed by one verification step per check."""

    edit = {
        "description": f"Correct the flag help in {TARGET}",
        "commands": [],
        "verification": CHECK,
        "expected_files": [TARGET],
        "ops": [{"op": "replace_in_file", "path": TARGET, "old": old, "new": NEW_REF}],
    }
    return [edit] + [
        {
            "description": "Run the check",
            "commands": [OTHER_CHECK],
            "verification": check,
            "expected_files": [],
        }
        for check in checks
    ]


def _numbered(plan: list[dict], numbers) -> list[dict]:
    return [
        {**copy.deepcopy(step), "step_number": number}
        for step, number in zip(plan, numbers, strict=True)
    ]


NUMBERING = {
    "omitted": lambda plan: plan,
    "positional": lambda plan: _numbered(plan, range(1, len(plan) + 1)),
    "zero_based": lambda plan: _numbered(plan, range(len(plan))),
    "text": lambda plan: _numbered(plan, (str(n + 1) for n in range(len(plan)))),
    "null": lambda plan: _numbered(plan, [None] * len(plan)),
}


@pytest.mark.parametrize("numbering", sorted(NUMBERING))
def test_kept_check_survives_whatever_step_numbers_the_model_sent(
    tmp_path, monkeypatch, _flow, numbering  # noqa: F811
):
    initial = NUMBERING[numbering](_steps(INVENTED_OLD, OTHER_CHECK))
    # Same obligation at the same position, written differently by the repair.
    repaired = _steps(OLD_REF, "python  -m py_compile pkg/filler.py")

    _root, ctx, _calls, terminal, result = _run(
        tmp_path, monkeypatch, initial, repaired
    )

    assert result == {"status": "completed"}, terminal
    plan = ctx.orchestration_state.plan
    assert [step["step_number"] for step in plan] == [1, 2]
    assert plan[0]["ops"] == repaired[0]["ops"]
    assert all(step["verification"] for step in plan)


def test_dropped_check_is_restored_for_an_unnumbered_plan(
    tmp_path, monkeypatch, _flow  # noqa: F811
):
    _root, ctx, _calls, terminal, result = _run(
        tmp_path,
        monkeypatch,
        _steps(INVENTED_OLD, OTHER_CHECK),
        _steps(OLD_REF, None),
    )

    assert result == {"status": "completed"}, terminal
    assert ctx.orchestration_state.plan[1]["verification"] == OTHER_CHECK


@pytest.mark.parametrize("numbering", ["omitted", "positional"])
def test_removed_check_still_fails_closed(
    tmp_path, monkeypatch, _flow, numbering  # noqa: F811
):
    initial = NUMBERING[numbering](
        _steps(INVENTED_OLD, OTHER_CHECK, "python -m py_compile pkg/__init__.py")
    )

    _root, _ctx, _calls, _terminal, result = _run(
        tmp_path, monkeypatch, initial, _steps(OLD_REF, OTHER_CHECK)
    )

    assert result == {"status": "failed", "reason": REMOVED}


@pytest.mark.usefixtures("small_source_budget")
@pytest.mark.parametrize("numbering", ["omitted", "positional"])
def test_ungrounded_edit_is_still_rejected_after_repair(
    tmp_path, monkeypatch, _flow, numbering  # noqa: F811
):
    plan = NUMBERING[numbering](_steps(INVENTED_OLD, OTHER_CHECK))

    _root, _ctx, calls, _terminal, result = _run(tmp_path, monkeypatch, plan, plan)

    assert result["status"] == "failed"
    assert result["reason"] != REMOVED
    assert len(calls.repair_prompts) == 1
