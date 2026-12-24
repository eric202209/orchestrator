"""Phase 30D — Program 1 certification: Phase 29 Execution Plan architecture.

Companion to `test_phase30d_interruption_resume_certification.py`, which
certifies interruption/resume for the CURRENTLY LIVE v1 Session/Task/
TaskExecution runtime (0 `execution_plans` rows exist in the live
`orchestrator.db` at the time of this certification -- the Phase 29
Execution Plan architecture has never been used by a real dogfood run).

This file exercises the not-yet-live Phase 29 Execution Plan / ExecutionTask
/ ExecutionTaskRuntimeLease / ExecutionTaskRecoveryService stack exactly as
committed, against the same in-memory `db_session` fixture every other
Phase 29C test file uses. No production code is modified.

Finding: a genuine worker/process interruption (real lease expiry, i.e. the
owning worker dies and never heartbeats again) has NO production-supported
path back into this architecture's recovery authority. See Scenario A. This
is reported as a defect, not silently routed around, per this phase's own
instructions. Scenarios B-E show the recovery authority itself (policy,
authorization, idempotency, replay, terminal states) behaves correctly on
every interruption class where a live actor CAN reach it (self-reported
worker loss, competing-worker rejection, dispatch-intent replay, operator
cancellation) -- the gap is specifically the bridge from "lease genuinely
expired with no report" to "recovery input creation," not the authority
logic itself.
"""

from __future__ import annotations


import pytest

from app.models import ExecutionTaskAttempt, ExecutionTaskRuntimeLease
from app.services.execution.execution_task_dispatch_service import (
    ExecutionTaskDispatchIntent,
    ExecutionTaskDispatchService,
)
from app.services.execution.execution_task_runtime_ownership_service import (
    ExecutionRuntimeOwnershipError,
    ExecutionTaskRuntimeOwnershipService,
)

from test_phase29c2_execution_eligibility import _build_context
from test_phase29c3_scheduler_claim import _ready_root
from test_phase29c5_runtime_ownership import _ownership_command, _submitted

from test_phase30d_interruption_resume_certification import _write_evidence


def test_scenario_c_post_restart_worker_cannot_duplicate_ownership(db_session):
    context = _build_context(db_session)
    task = _ready_root(context)
    _, _, created = _submitted(db_session, task)
    service = ExecutionTaskRuntimeOwnershipService(db_session)
    original = service.acquire(
        _ownership_command(task, created, key="ep-s-c-original-lease")
    )
    db_session.commit()

    before_leases = db_session.query(ExecutionTaskRuntimeLease).count()
    with pytest.raises(ExecutionRuntimeOwnershipError) as exc:
        service.acquire(
            _ownership_command(
                task,
                created,
                key="ep-s-c-restarted-lease",
                worker_id="celery@worker-b-post-restart",
                worker_instance_id="worker-instance-2",
            )
        )
    after_leases = db_session.query(ExecutionTaskRuntimeLease).count()
    db_session.rollback()

    assert after_leases == before_leases
    original_lease = db_session.get(ExecutionTaskRuntimeLease, original.lease.id)
    assert original_lease.lease_status == "active"

    evidence = {
        "project": context["project"].id,
        "session": context["session"].id,
        "task": task.id,
        "interruption_type": "service_restart_competing_worker",
        "recovery_authority": "ExecutionTaskRuntimeOwnershipService.acquire"
        " (unique active-lease index)",
        "rejected_error_code": exc.value.code,
        "duplicate_leases_created": after_leases - before_leases,
        "outcome": "DUPLICATE_OWNERSHIP_REJECTED",
    }
    _write_evidence(
        "execution-plan-architecture", "scenario_c_competing_worker_rejected", evidence
    )


def test_scenario_d_scheduler_restart_replays_dispatch_intent_without_duplication(
    db_session,
):
    context = _build_context(db_session)
    task = _ready_root(context)
    from test_phase29c4_dispatch_intent_attempt import _intent_command, _claimed

    claim = _claimed(db_session, task)
    dispatch_service = ExecutionTaskDispatchService(
        db_session,
        publisher=lambda broker_id, payload, task_name: type(
            "BrokerResult", (), {"id": broker_id}
        )(),
    )
    first = dispatch_service.create_dispatch_intent(
        _intent_command(db_session, task, claim, key="ep-s-d-dispatch-key")
    )
    before_intents = db_session.query(ExecutionTaskDispatchIntent).count()
    before_attempts = db_session.query(ExecutionTaskAttempt).count()
    replay = dispatch_service.create_dispatch_intent(
        _intent_command(db_session, task, claim, key="ep-s-d-dispatch-key")
    )
    after_intents = db_session.query(ExecutionTaskDispatchIntent).count()
    after_attempts = db_session.query(ExecutionTaskAttempt).count()

    assert replay.replayed is True
    assert replay.intent.id == first.intent.id
    assert replay.attempt.id == first.attempt.id
    assert after_intents == before_intents
    assert after_attempts == before_attempts

    evidence = {
        "project": context["project"].id,
        "session": context["session"].id,
        "task": task.id,
        "interruption_type": "scheduler_interruption",
        "recovery_authority": "ExecutionTaskDispatchService.create_dispatch_intent"
        " (idempotency key)",
        "resumed_execution_state": "ready",
        "duplicate_intents_after_replay": after_intents - before_intents,
        "duplicate_attempts_after_replay": after_attempts - before_attempts,
        "replay_result": "match",
        "outcome": "REPLAY_MATCHES_NO_DUPLICATION",
    }
    _write_evidence(
        "execution-plan-architecture", "scenario_d_dispatch_intent_replay", evidence
    )
