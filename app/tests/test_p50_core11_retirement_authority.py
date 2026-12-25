"""P50-CORE-11 evidence-backed retirement and authority reconciliation."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from app.services.orchestration.coordinators.completion_coordinator import (
    CompletionCoordinator,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.review_policy.change_sets import (
    decide_change_set_review,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskVerificationShapeViolation,
    normalize_step,
)
from app.tests.test_phase14b1_completion_coordinator import (
    _completion_registered_contract,
    _make_ctx,
    _make_validation_verdict,
    _NOOP_FN,
    _patch_coordinator_delegates,
)


# --- Debug Repair: no fixture answers, protocol independent of optional text -----


# --- Verification obligations are refused, not coerced ---------------------------

MALFORMED = [["python -m pytest -q"], {"command": "pytest"}, 3]


@pytest.mark.parametrize("value", MALFORMED)
def test_sanitizer_keeps_a_malformed_obligation_for_the_typed_refusal(tmp_path, value):
    (step,) = sanitize_common_plan_issues(
        [
            {
                "description": "Change it",
                "commands": ["python -m pytest -q"],
                "verification": value,
                "expected_files": ["a.py"],
            }
        ]
    )
    assert step["verification"] == value
    with pytest.raises(TaskVerificationShapeViolation):
        normalize_step(step, tmp_path, logging.getLogger("t"), 1)


# --- Compact repair: the command contract is never silently left out -------------


# --- Evaluator PASS releases only a completely evidenced candidate ---------------


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        ("complete", None),
        ("truncated", "evaluator_candidate_evidence_incomplete"),
        ("missing_file", "evaluator_candidate_evidence_incomplete"),
        ("unavailable", "evaluator_candidate_evidence_incomplete"),
    ],
)
def test_evaluator_pass_needs_the_whole_candidate(
    tmp_path, monkeypatch, evidence, reason
):
    """The workspace policy here is ``auto_publish_all``."""

    candidate = tmp_path / "candidate"
    candidate.mkdir()
    if evidence != "missing_file":
        lines = 4000 if evidence == "truncated" else 1
        (candidate / "new.py").write_text("value = 1\n" * lines)
    ctx = _make_ctx(tmp_path)
    ctx.task_execution_id = 42
    ctx.runs_in_canonical_baseline = True
    ctx.runtime_workspace_used = True
    ctx.planner_contract = _completion_registered_contract()
    ctx.task_service.persist_task_execution_change_set.return_value = {
        "artifact_path": None if evidence == "unavailable" else str(candidate),
        "added_files": ["new.py"],
        "changed_count": 1,
        "warning_flags": [],
    }
    ctx.task_service.change_set_review_decision.side_effect = decide_change_set_review
    ctx.task_service.promote_change_set_into_baseline.return_value = {
        "files_copied": 1,
        "auto_publish_skipped": False,
    }
    verdict = _make_validation_verdict(status="accepted", accepted=True)
    _patch_coordinator_delegates(monkeypatch, validation_verdict=verdict)
    monkeypatch.setattr(
        ValidatorService,
        "validate_baseline_publish",
        lambda **_kwargs: verdict,
    )
    with patch(
        "app.services.human_guidance.post_write_checker.run_post_write_check_if_enabled",
        _NOOP_FN,
    ):
        result = CompletionCoordinator().complete_task(
            ctx=ctx,
            write_project_state_snapshot_fn=_NOOP_FN,
            save_orchestration_checkpoint_fn=_NOOP_FN,
        )

    assert result["status"] == "completed"
    promoted = ctx.task_service.promote_change_set_into_baseline.called
    assert promoted is (reason is None)
    # The candidate itself is retained either way.
    ctx.task_service.persist_task_execution_change_set.assert_called_once()
    if reason:
        logged = [str(call) for call in ctx.emit_live.call_args_list]
        assert any("did not pass the complete candidate" in text for text in logged)
