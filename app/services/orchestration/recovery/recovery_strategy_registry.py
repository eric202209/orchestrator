"""Phase 17A/17B: Recovery Strategy Registry.

Routes every FailureEvent through the policy table and emits a deterministic
audit event for each recovery routing decision.

Phase 17A: emit RECOVERY_DECISION_ROUTED / RECOVERY_NOISE_ANNOTATED for every
routing decision. Handle annotate_and_continue in FailureCoordinator.

P47-ARCH-23 retired the Phase 17B terminal Reflection request: it always
ended terminal and nothing consumed its output.  Historical
``recovery_reflection_*`` events stay readable through ``EventType``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from app.services.orchestration.events.event_types import EventType
from app.services.workspace.control_state_paths import (
    control_state_location_for,
)
from app.services.orchestration.recovery.execution_recovery_service import (
    ExecutionRecoveryService,
)
from app.services.orchestration.recovery.failure_event import FailureEvent
from app.services.orchestration.recovery.recovery_context import RecoveryContext
from app.services.orchestration.recovery.recovery_lifecycle import RecoveryLifecycle
from app.services.orchestration.recovery.recovery_outcome import RecoveryOutcome
from app.services.orchestration.recovery.recovery_policy import (
    PolicyRule,
    PolicyTable,
)

logger = logging.getLogger(__name__)

# ── Dataclasses ───────────────────────────────────────────────────────────────


@dataclass
class RecoveryDecision:
    """The output of the registry: which strategy was selected and why."""

    failure_event: FailureEvent
    strategy: str  # effective strategy after all guards (may differ from policy)
    policy_rule: PolicyRule
    policy_version: str
    signature_hash: Optional[str]
    budget_state: Optional[dict]  # placeholder; unused in 17A/17B
    timestamp: str


# ── Internal event helpers ────────────────────────────────────────────────────


def _emit(
    event_type: str,
    details: dict,
    project_dir: Any,
    session_id: Optional[int],
    task_id: Optional[int],
) -> None:
    if project_dir is None or session_id is None or task_id is None:
        return
    try:
        from app.services.orchestration.state.persistence import (
            append_orchestration_event,
        )

        append_orchestration_event(
            project_dir=project_dir,
            session_id=session_id,
            task_id=task_id,
            event_type=event_type,
            details=details,
        )
    except Exception as exc:
        logger.debug("[17B] event emit failed (%s): %s", event_type, exc)


def _emit_decision_event(
    decision: RecoveryDecision,
    project_dir: Any,
    session_id: Optional[int],
    task_id: Optional[int],
) -> None:
    if decision.strategy == "annotate_and_continue":
        event_type = EventType.RECOVERY_NOISE_ANNOTATED
    else:
        event_type = EventType.RECOVERY_DECISION_ROUTED

    _emit(
        event_type,
        {
            "failure_class": decision.failure_event.failure_class,
            "strategy": decision.strategy,
            "policy_version": decision.policy_version,
            "signature_hash": decision.signature_hash,
            "source": decision.failure_event.source,
            "exception_type": decision.failure_event.exception_type,
            "orchestration_status": decision.failure_event.orchestration_status,
            "session_id": session_id,
            "task_id": task_id,
            "timestamp": decision.timestamp,
        },
        project_dir,
        session_id,
        task_id,
    )


# ── Registry ──────────────────────────────────────────────────────────────────


class RecoveryStrategyRegistry:
    """Routes a FailureEvent to a strategy via the PolicyTable."""

    @staticmethod
    def route(
        failure_event: FailureEvent,
        *,
        project_dir: Any = None,
        session_id: Optional[int] = None,
        task_id: Optional[int] = None,
        orchestration_state: Any = None,
    ) -> RecoveryDecision:
        """Look up the policy rule and emit the routing audit event.

        Routing is deterministic and makes no provider request.
        """
        rule = PolicyTable.lookup(failure_event.failure_class)
        effective_strategy = rule.strategy
        control_state = (
            control_state_location_for(project_dir, orchestration_state)
            if project_dir is not None
            else None
        )

        decision = RecoveryDecision(
            failure_event=failure_event,
            strategy=effective_strategy,
            policy_rule=rule,
            policy_version=PolicyTable.VERSION,
            signature_hash=failure_event.signature_hash,
            budget_state=None,
            timestamp=datetime.now(UTC).isoformat(),
        )
        _emit_decision_event(decision, control_state, session_id, task_id)
        logger.debug(
            "[17A] recovery routed: failure_class=%s policy=%s effective=%s",
            failure_event.failure_class,
            rule.strategy,
            effective_strategy,
        )
        return decision

    @staticmethod
    def execute_recovery(
        *,
        context: RecoveryContext,
    ) -> RecoveryOutcome:
        """Phase 17C-3: registry entry point for active execution recovery.

        Emits a routing audit event, then delegates to
        ExecutionRecoveryService.attempt_recovery() exactly once with context
        values unpacked unchanged. ExecutionRecoveryService owns all recovery
        behavior, budget, and its own EXECUTION_RECOVERY_* audit events; this
        method owns the canonical registry-level lifecycle.
        """
        started_at = time.perf_counter()
        strategy_name = "execution_recovery"
        _emit(
            EventType.RECOVERY_DECISION_ROUTED,
            {
                "failure_class": getattr(context.evidence, "failure_class", None),
                "strategy": strategy_name,
                "scope": context.scope,
                "step_index": context.step_index,
                "session_id": context.session_id,
                "task_id": context.task_id,
                "timestamp": datetime.now(UTC).isoformat(),
            },
            context.control_state_location,
            context.session_id,
            context.task_id,
        )
        lifecycle = RecoveryLifecycle(context=context, strategy_name=strategy_name)
        lifecycle.started()
        try:
            result = ExecutionRecoveryService.attempt_recovery(
                project_dir=context.project_dir,
                session_id=context.session_id,
                task_id=context.task_id,
                evidence=context.evidence,
                orchestration_state=context.orchestration_state,
                scope=context.scope,
                step_index=context.step_index,
                parent_event_id=context.parent_event_id,
                llm_callable=context.llm_callable,
                command_runner=context.command_runner,
                validator_callable=context.validator_callable,
            )
        except Exception as exc:
            lifecycle.failed(error=str(exc))
            raise

        succeeded = result.get("status") == "success"
        if succeeded:
            lifecycle.completed(result=result)
            lifecycle.resumed(result=result)
        else:
            lifecycle.failed(result=result)

        return RecoveryOutcome(
            succeeded=succeeded,
            resumed_execution=succeeded,
            strategy_name=strategy_name,
            duration_ms=max(0, int((time.perf_counter() - started_at) * 1000)),
            failure_class=str(getattr(context.evidence, "failure_class", "") or ""),
            recovery_context=context,
            audit_event_ids=lifecycle.audit_event_ids,
            strategy_result=result,
        )
