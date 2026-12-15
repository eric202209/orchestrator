"""P49-CORE-16-R1 provider-free verification-environment recovery controls."""

from __future__ import annotations

from types import SimpleNamespace

from app.services.orchestration.phases import execution_loop
from app.services.orchestration.execution.execution_flow import (
    verification_environment_recovery_record,
)
from app.services.workspace.changeset_service import (
    VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME,
    project_verification_environment_review_decision,
)


COMMAND = "python -m pytest -q tests"


def _evidence(
    *,
    command: str = COMMAND,
    exit_code: int = 2,
    execution_kind: str = "host_sandbox",
):
    return {
        "declared_command": command,
        "declared_command_sha256": "a" * 64,
        "command": command,
        "command_sha256": "b" * 64,
        "execution_kind": execution_kind,
        "status": "completed",
        "command_execution_status": "completed",
        "verification_status": "failed",
        "process_exit_code": exit_code,
        "started_at": "2026-12-15T00:00:00+00:00",
        "ended_at": "2026-12-15T00:00:01+00:00",
        "duration_seconds": 1.0,
        "output_sha256": "c" * 64,
    }


def _refusal(**overrides):
    value = {
        "execution_kind": "unsupported_environment",
        "refusal_class": "unsupported_operation",
        "reason": "sandbox_module_unavailable:whatever",
        "capture_error": "",
        "command": COMMAND,
    }
    value.update(overrides)
    return value


def test_recovery_requires_actual_contained_failure_evidence():
    record = verification_environment_recovery_record(
        refusal=_refusal(),
        evidence_records=[_evidence()],
        evidence_ref="verification/evidence.jsonl#1",
        accepted_plan_identity="plan:1",
        accepted_path_authority_identity="apa:1",
    )

    assert record is not None
    assert record["schema"] == "openclaw.verification_environment_recovery.v1"
    assert record["operator_action_required"] is True
    assert record["source_mutation_authorized"] is False
    assert record["original_verification"]["command"] == COMMAND
    assert record["original_verification"]["status"] == "failed"
    assert record["accepted_plan_identity"] == "plan:1"
    assert record["accepted_path_authority_identity"] == "apa:1"
    assert record["evidence_ref"] == "verification/evidence.jsonl#1"

    assert (
        verification_environment_recovery_record(
            refusal=_refusal(refusal_class="runtime_admission"),
            evidence_records=[_evidence()],
        )
        is None
    )
    assert (
        verification_environment_recovery_record(
            refusal=_refusal(),
            evidence_records=[_evidence(execution_kind="unknown")],
        )
        is None
    )
    assert (
        verification_environment_recovery_record(
            refusal=None,
            evidence_records=[_evidence(exit_code=0)],
        )
        is None
    )


def test_terminal_arbitration_emits_review_handoff_without_repair_authority(
    monkeypatch,
):
    events = []
    monkeypatch.setattr(
        execution_loop,
        "save_orchestration_checkpoint",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        execution_loop,
        "_persist_terminal_execution_failure",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        execution_loop,
        "append_orchestration_event",
        lambda **kwargs: events.append(kwargs) or {"event_id": "event:1"},
    )

    state = SimpleNamespace(
        status=None,
        abort_reason=None,
        record_failure=lambda step: None,
        project_dir="/isolated/workspace",
    )
    step_record = SimpleNamespace(
        error_message="",
        verification_evidence_ref="verification/evidence.jsonl#1",
    )
    refusal = _refusal()
    result = execution_loop._fail_verification_not_started(
        db=object(),
        session=object(),
        project=object(),
        task=object(),
        session_task_link=object(),
        session_id=342,
        task_id=393,
        prompt="frozen task",
        task_execution_id=489,
        orchestration_state=state,
        step_index=3,
        step_record=step_record,
        refusal=refusal,
        verification_evidence_records=[_evidence()],
        accepted_plan_identity="plan:1",
        accepted_path_authority_identity="apa:1",
        emit_live=lambda *args, **kwargs: None,
        restore_workspace_snapshot_if_needed=lambda reason: None,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
    )

    recovery = result["verification_environment_recovery"]
    assert result["reason"] == "verification_unsupported_operation"
    assert recovery["status"] == "review_required"
    assert recovery["source_mutation_authorized"] is False
    assert recovery["promotion_authorized"] is False
    assert events[0]["details"]["verification_environment_recovery"] == recovery


def test_recovery_is_generic_and_does_not_claim_a_supported_success():
    command = "python -m pytest -q tests/test_other.py"
    refusal = _refusal(
        command=command,
        reason="sandbox_module_unavailable:sample_missing",
    )
    evidence = _evidence(command=command)
    recovery = verification_environment_recovery_record(
        refusal=refusal,
        evidence_records=[evidence],
    )

    assert recovery is not None
    assert recovery["original_verification"]["command"] == command
    assert recovery["original_verification"]["status"] == "failed"
    assert recovery["alternative_verification"] is None


def test_review_projection_holds_candidate_and_preserves_obligation(tmp_path):
    candidate = {
        "target_path": str(tmp_path),
        "added_files": ["src/fix.py"],
        "modified_files": [],
        "deleted_files": [],
        "changed_count": 1,
        "warning_flags": [],
    }
    recovery = verification_environment_recovery_record(
        refusal=_refusal(),
        evidence_records=[_evidence()],
        evidence_ref="verification/evidence.jsonl#1",
        accepted_plan_identity="plan:1",
        accepted_path_authority_identity="apa:1",
    )
    decision = project_verification_environment_review_decision(
        {"outcome": "execution_not_completed", "publication_eligible": False},
        candidate,
        recovery,
    )

    assert decision["outcome"] == VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME
    assert decision["held_for_review"] is True
    assert decision["review_required"] is True
    assert decision["publication_eligible"] is False
    assert decision["operator_action_required"] is True
    assert decision["candidate_delta_identity"].startswith("sha256:")
    assert decision["verification_environment_recovery"] == recovery
    assert (
        decision["verification_environment_recovery"]["source_mutation_authorized"]
        is False
    )
    assert (
        decision["verification_environment_recovery"]["original_verification"][
            "command"
        ]
        == COMMAND
    )


def test_recovery_projection_rejects_missing_candidate_and_holds_failed_alternative():
    recovery = verification_environment_recovery_record(
        refusal=_refusal(), evidence_records=[_evidence()]
    )
    assert (
        project_verification_environment_review_decision(
            {}, {"changed_count": 0}, recovery
        )
        is None
    )
    decision = project_verification_environment_review_decision(
        {},
        {"changed_count": 1},
        {**recovery, "alternative_verification": {"status": "failed"}},
    )
    assert decision["outcome"] == VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME
    assert decision["publication_eligible"] is False
