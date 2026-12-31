"""Workflow lifecycle binding over the R3A workflow budget (Phase 40E-4R3B-1).

This module owns no table and performs no provider I/O; every durable write
goes through ``workflow_budget``. While ``WORKFLOW_BUDGET_ENFORCEMENT_ENABLED``
is false (the default) every function returns without touching the database,
so legacy attempts stay unbound and ``LEGACY_UNENFORCED``.

Binding hooks run only after the caller has committed the attempt row: R3A
writes on a separate ``BEGIN IMMEDIATE`` connection that can neither see an
uncommitted row nor take the lock the caller holds. Hooks never raise; a
failed or ambiguous binding leaves the attempt unbound, and the Worker's
``require_dispatch_identity`` admission check is the single fail-closed point.
No caller here derives lineage from ``(session_id, task_id)``.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import socket
from typing import Any, Iterator
import uuid

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import (
    WORKFLOW_INPUT_BYTES_DEFAULT,
    WORKFLOW_INPUT_BYTES_MAX,
    WORKFLOW_INPUT_BYTES_MIN,
    settings,
)
from app.models import (
    ExecutorLaunchIntent,
    OneShotAuthorizationClaim,
    OneShotExecutionAuthorization,
    PlanningSession,
    ProviderRequestReservation,
    RequestChangesIssuanceWitness,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
    WorkflowBudget,
    WorkflowTaskExecutionBinding,
)
from app.services.execution.workflow_budget import (  # noqa: F401 - also the usage entry point
    SETTLED_USAGE_SOURCES,
    BindingKind,
    BudgetOutcome,
    EnforcementMode,
    InvalidBudgetPolicy,
    ReservationStatus,
    WorkflowBudgetPolicy,
    WorkflowBudgetSchemaUnavailable,
    WorkflowKind,
    bind_task_execution_attempt,
    close_workflow,
    create_planning_session_workflow,
    create_task_execution_workflow,
    open_session_workflow_uuids,
    mark_dispatch_started,
    new_idempotency_key,
    normalize_provider_usage,
    record_provider_usage,
    record_reservation_outcome,
    resolve_planning_session_workflow,
    resolve_task_execution_binding,
    resolve_task_execution_workflow,
    reserve_provider_request,
    trusted_utc_now,
    validate_budget_policy,
)

from app.services.execution.coding_workflow import (
    INVOCATION_KEY,
    ITERATIVE,
    ITERATIVE_POLICY_ID,
    PLAN,
    attempt_workflow,
    new_attempt_workflow,
)

logger = logging.getLogger(__name__)

DISPATCH_PENDING_BINDING = "PENDING_BINDING"
DISPATCH_READY = "READY"
DISPATCH_CLAIMED = "CLAIMED"
DISPATCH_TERMINAL = "TERMINAL"
DISPATCH_REFUSED = "REFUSED"
_DISPATCH_KINDS = frozenset({"ROOT", "RETRY", "RECOVERY"})
_SAME_ATTEMPT_CONTINUATION_KINDS = frozenset({"celery_retry", "backend_capacity"})
_DISPATCH_LEASE_SECONDS = 120
_DISPATCH_RETRY_BASE_SECONDS = 300
_DISPATCH_RETRY_MAX_SECONDS = 3600
_DISPATCH_ENVELOPE_MAX_BYTES = 16384
_DISPATCH_SECRET_KEY_PARTS = (
    "api_key",
    "authorization",
    "credential",
    "password",
    "secret",
    "token",
)

WORKFLOW_IDENTITY_INVALID = "workflow_identity_invalid"


class WorkflowLifecycleError(RuntimeError):
    """Enforced workflow identity is missing, invalid, closed, or mismatched."""

    failure_category = WORKFLOW_IDENTITY_INVALID

    def __init__(self, reason: str):
        super().__init__(f"{WORKFLOW_IDENTITY_INVALID}: {reason}")
        self.reason = reason


WORKFLOW_RESOURCE_EXHAUSTED = "workflow_resource_exhausted"
WORKFLOW_ENFORCEMENT_UNSUPPORTED = "workflow_enforcement_unsupported"
WORKFLOW_INPUT_LIMIT_EXCEEDED = "workflow_input_limit_exceeded"
# This is the immutable safety ceiling for the configurable policy. The
# default is deliberately below it so a deployment can choose a sufficient
# bounded allowance without turning the limit into an unbounded setting.
MAX_ENFORCED_PROVIDER_INPUT_BYTES = WORKFLOW_INPUT_BYTES_MAX
DEFAULT_ENFORCED_PROVIDER_INPUT_BYTES = WORKFLOW_INPUT_BYTES_DEFAULT
# Limits of the iterative workflow. They leave the policy of every other attempt
# alone. The size of one request has the product's own ceiling; the rest is configured.
ITERATIVE_MAX_INPUT_BYTES = WORKFLOW_INPUT_BYTES_MAX
OPAQUE_ENFORCEMENT_BACKENDS = frozenset({"local_openclaw", "remote_openclaw_gateway"})


class WorkflowEnforcementUnsupported(RuntimeError):
    """The selected opaque provider route cannot honor hard enforcement."""

    failure_category = "unsupported_enforcement"
    provider_failure_classification = WORKFLOW_ENFORCEMENT_UNSUPPORTED
    code = WORKFLOW_ENFORCEMENT_UNSUPPORTED

    def __init__(self, *, runtime_role: str, backend: str):
        self.runtime_role = runtime_role
        self.backend = backend
        super().__init__(
            f"{WORKFLOW_ENFORCEMENT_UNSUPPORTED}: {backend} for {runtime_role}"
        )


class WorkflowInputLimitExceeded(RuntimeError):
    """A final serialized request exceeds the enforced input byte bound."""

    failure_category = "resource_exhaustion"
    provider_failure_classification = WORKFLOW_INPUT_LIMIT_EXCEEDED
    code = WORKFLOW_INPUT_LIMIT_EXCEEDED

    def __init__(
        self,
        *,
        input_bytes: int,
        max_input_bytes: int,
        stage: str,
        runtime_role: str,
    ):
        self.input_bytes = input_bytes
        self.max_input_bytes = max_input_bytes
        self.stage = stage
        self.runtime_role = runtime_role
        super().__init__(
            f"{WORKFLOW_INPUT_LIMIT_EXCEEDED}: {input_bytes} > {max_input_bytes} "
            f"wire bytes stage={stage} role={runtime_role}"
        )


class WorkflowResourceExhausted(RuntimeError):
    """A provider request was refused by the enforced workflow allowance."""

    failure_category = "resource_exhaustion"
    provider_failure_classification = WORKFLOW_RESOURCE_EXHAUSTED
    code = WORKFLOW_RESOURCE_EXHAUSTED

    def __init__(self, outcome: BudgetOutcome, *, stage: str, runtime_role: str):
        self.outcome = outcome
        self.stage = stage
        self.runtime_role = runtime_role
        super().__init__(
            f"{WORKFLOW_RESOURCE_EXHAUSTED}: {outcome.value} "
            f"stage={stage} role={runtime_role}"
        )


def require_supported_provider_route(*, backend: str, runtime_role: str) -> None:
    """Refuse provider-mediated routes that cannot honor hard enforcement."""

    if not enforcement_enabled():
        return
    normalized_backend = str(backend or "").strip()
    if normalized_backend in OPAQUE_ENFORCEMENT_BACKENDS:
        raise WorkflowEnforcementUnsupported(
            runtime_role=str(runtime_role or "legacy"),
            backend=normalized_backend,
        )


def is_workflow_dispatch_refusal(error: BaseException) -> bool:
    """Identify typed resource/capability refusals that must not be retried."""

    if isinstance(
        error,
        (
            WorkflowResourceExhausted,
            WorkflowEnforcementUnsupported,
            WorkflowInputLimitExceeded,
        ),
    ):
        return True
    classification = getattr(error, "provider_failure_classification", None) or getattr(
        error, "classification", None
    )
    return classification in {
        WORKFLOW_RESOURCE_EXHAUSTED,
        WORKFLOW_ENFORCEMENT_UNSUPPORTED,
        WORKFLOW_INPUT_LIMIT_EXCEEDED,
    }


def require_provider_input_bound(
    payload: bytes | bytearray | str,
    *,
    stage: str,
    runtime_role: str,
    max_input_bytes: int | None = None,
) -> int:
    """Refuse an oversized final serialized request before admission/transport.

    ``max_input_bytes`` is the bound of the workflow's own policy, if it has one.
    """

    if isinstance(payload, str):
        size = len(payload.encode("utf-8"))
    else:
        size = len(payload)
    if not enforcement_enabled():
        return size
    if max_input_bytes is None:
        max_input_bytes = configured_provider_input_limit()
    if size > max_input_bytes:
        raise WorkflowInputLimitExceeded(
            input_bytes=size,
            max_input_bytes=max_input_bytes,
            stage=str(stage or "provider_invocation").strip()[:120],
            runtime_role=str(runtime_role or "legacy").strip()[:120],
        )
    return size


def configured_provider_input_limit() -> int:
    """Return the validated finite input bound for the current policy."""

    value = getattr(settings, "WORKFLOW_BUDGET_MAX_INPUT_BYTES", None)
    if type(value) is not int or not (
        WORKFLOW_INPUT_BYTES_MIN <= value <= MAX_ENFORCED_PROVIDER_INPUT_BYTES
    ):
        raise WorkflowLifecycleError("provider_input_policy_invalid")
    return value


def _effective_policy_version() -> str:
    """Bind the input bound into the durable policy identity."""

    base = str(settings.WORKFLOW_BUDGET_POLICY_VERSION or "")
    suffix = f".i{configured_provider_input_limit()}"
    version = base if base.endswith(suffix) else f"{base}{suffix}"
    if len(version) > 32:
        raise WorkflowLifecycleError("policy_invalid")
    return version


def _require_current_policy_snapshot(workflow: Any) -> None:
    """Reject live policy changes for an already admitted workflow."""

    try:
        kind = WorkflowKind(workflow.workflow_kind)
    except (TypeError, ValueError) as exc:
        raise WorkflowLifecycleError("workflow_policy_invalid") from exc
    policy = active_policy(kind)
    if workflow.policy_id == ITERATIVE_POLICY_ID:
        policy = _iterative_policy()
    if policy is None or any(
        (
            workflow.policy_id != policy.policy_id,
            workflow.policy_version != policy.policy_version,
            workflow.max_requests != policy.max_requests,
            workflow.max_duration_seconds != policy.max_duration_seconds,
        )
    ):
        raise WorkflowLifecycleError("workflow_policy_changed")


@dataclass
class ProviderDispatchLease:
    """The local authorization for one durable provider dispatch."""

    reservation_uuid: str | None
    timeout_seconds: float | None
    db: Session | None
    # Who sent the request; without a reservation, the only attribution.
    task_execution_id: int | None = None
    stage: str | None = None
    runtime_role: str | None = None
    # Set by the adapter from the provider response, before ``finish``.
    usage: Any = None
    _finished: bool = False

    @property
    def enforced(self) -> bool:
        return self.reservation_uuid is not None

    def finish(
        self, status: ReservationStatus, *, outcome_code: str | None = None
    ) -> None:
        """Settle the reservation, if any, and record the reported usage once."""

        if self._finished or self.db is None:
            return
        self._finished = True
        if self.reservation_uuid is not None:
            try:
                record_reservation_outcome(
                    self.db,
                    self.reservation_uuid,
                    status,
                    outcome_code=outcome_code,
                )
            except Exception:
                # A missing terminal transition is conservatively recoverable by
                # the existing stale-reservation sweep; never turn a provider
                # result into a second provider request while reporting it.
                logger.warning(
                    "[WORKFLOW_BUDGET] provider outcome transition uncertain reservation=%s",
                    self.reservation_uuid,
                )
        # After settlement and in its own transaction: a lost usage record
        # must never change the recorded outcome.
        try:
            recorded = record_provider_usage(
                self.db,
                self.reservation_uuid,
                self.usage,
                task_execution_id=self.task_execution_id,
                stage=self.stage,
                runtime_role=self.runtime_role,
            )
        except Exception:
            recorded = False
        if not recorded:
            logger.warning(
                "[WORKFLOW_BUDGET] provider usage was not recorded reservation=%s "
                "task_execution_id=%s",
                self.reservation_uuid,
                self.task_execution_id,
            )


def admit_provider_request(
    db: Session | None,
    *,
    identity: WorkflowRuntimeIdentity | None,
    stage: str,
    runtime_role: str,
    timeout_seconds: float | int | None,
    task_execution_id: int | None = None,
    retry_of_reservation_uuid: str | None = None,
) -> ProviderDispatchLease:
    """Authorize one outbound request at the provider dispatch boundary.

    Disabled mode reserves nothing and never refuses; its lease only records
    the reported usage of a request that belongs to a TaskExecution. Enabled
    mode consumes a fresh request allowance and commits the dispatch marker
    before the caller sends bytes. An uncertain reservation or dispatch marker
    fails closed; it is never treated as permission to send.
    """

    configured_timeout = (
        float(timeout_seconds) if isinstance(timeout_seconds, (int, float)) else None
    )
    normalized_stage = str(stage or "provider_invocation").strip()[:120]
    normalized_role = str(runtime_role or "legacy").strip()[:120]
    if not enforcement_enabled():
        return ProviderDispatchLease(
            None,
            configured_timeout,
            db if type(task_execution_id) is int else None,
            task_execution_id=task_execution_id,
            stage=normalized_stage,
            runtime_role=normalized_role,
        )
    if db is None or not isinstance(identity, WorkflowRuntimeIdentity):
        raise WorkflowLifecycleError("provider_workflow_identity_missing")
    workflow = (
        db.query(WorkflowBudget)
        .filter(WorkflowBudget.workflow_uuid == identity.workflow_uuid)
        .first()
    )
    if workflow is None:
        raise WorkflowLifecycleError("workflow_not_found")
    _require_current_policy_snapshot(workflow)

    reservation = reserve_provider_request(
        db,
        workflow_uuid=identity.workflow_uuid,
        idempotency_key=new_idempotency_key(),
        stage=normalized_stage,
        runtime_role=normalized_role,
        task_execution_id=(
            task_execution_id
            if task_execution_id is not None
            else identity.task_execution_id
        ),
        retry_of_reservation_uuid=retry_of_reservation_uuid,
    )
    # A reconciled result proves that an allowance exists, but not that this
    # process owns the send. The dispatch transition below must be fresh.
    if (
        not reservation.reserved
        or reservation.reconciled
        or reservation.reservation is None
    ):
        raise WorkflowResourceExhausted(
            reservation.outcome,
            stage=normalized_stage,
            runtime_role=normalized_role,
        )
    transition = mark_dispatch_started(db, reservation.reservation.reservation_uuid)
    if not transition.dispatch_permitted:
        if (
            transition.reservation is not None
            and transition.reservation.status == ReservationStatus.RESERVED.value
        ):
            record_reservation_outcome(
                db,
                transition.reservation.reservation_uuid,
                ReservationStatus.CANCELLED,
                outcome_code=transition.outcome.value,
            )
        raise WorkflowResourceExhausted(
            transition.outcome,
            stage=normalized_stage,
            runtime_role=normalized_role,
        )
    remaining = transition.remaining_seconds
    effective_timeout = (
        min(configured_timeout, remaining)
        if configured_timeout is not None and remaining is not None
        else remaining if configured_timeout is None else configured_timeout
    )
    if effective_timeout is not None and effective_timeout <= 0:
        record_reservation_outcome(
            db,
            reservation.reservation.reservation_uuid,
            ReservationStatus.CANCELLED,
            outcome_code=BudgetOutcome.WORKFLOW_INFERENCE_DEADLINE_EXCEEDED.value,
        )
        raise WorkflowResourceExhausted(
            BudgetOutcome.WORKFLOW_INFERENCE_DEADLINE_EXCEEDED,
            stage=normalized_stage,
            runtime_role=normalized_role,
        )
    return ProviderDispatchLease(
        reservation.reservation.reservation_uuid,
        effective_timeout,
        db,
    )


RETAINED_EXECUTION_EVIDENCE_CONFLICT = "RETAINED_EXECUTION_EVIDENCE_CONFLICT"


class RetainedExecutionEvidenceConflict(RuntimeError):
    """A destructive operation targets rows referenced by immutable evidence."""


def retained_execution_evidence_exists(
    db: Session,
    *,
    project_ids=(),
    session_ids=(),
    task_ids=(),
    planning_session_ids=(),
) -> bool:
    """Check Phase 39/40 evidence references for the requested owned graph."""

    project_ids = set(project_ids)
    session_ids = set(session_ids)
    task_ids = set(task_ids)
    planning_session_ids = set(planning_session_ids)
    if project_ids:
        session_ids.update(
            row[0]
            for row in db.query(SessionModel.id)
            .filter(SessionModel.project_id.in_(project_ids))
            .all()
        )
        task_ids.update(
            row[0]
            for row in db.query(Task.id).filter(Task.project_id.in_(project_ids)).all()
        )
        planning_session_ids.update(
            row[0]
            for row in db.query(PlanningSession.id)
            .filter(PlanningSession.project_id.in_(project_ids))
            .all()
        )

    execution_scope = []
    if session_ids:
        execution_scope.append(TaskExecution.session_id.in_(session_ids))
    if task_ids:
        execution_scope.append(TaskExecution.task_id.in_(task_ids))
    execution_ids = set()
    if execution_scope:
        execution_ids.update(
            row[0] for row in db.query(TaskExecution.id).filter(or_(*execution_scope))
        )

    def exists(model, *conditions) -> bool:
        conditions = [condition for condition in conditions if condition is not None]
        return (
            bool(conditions)
            and db.query(model).filter(or_(*conditions)).first() is not None
        )

    def direct_project(model):
        return getattr(model, "project_id").in_(project_ids) if project_ids else None

    def direct_session(model):
        return getattr(model, "session_id").in_(session_ids) if session_ids else None

    def direct_task(model):
        return getattr(model, "task_id").in_(task_ids) if task_ids else None

    def direct_execution(model):
        if execution_ids and hasattr(model, "task_execution_id"):
            return getattr(model, "task_execution_id").in_(execution_ids)
        return None

    if exists(
        OneShotExecutionAuthorization,
        direct_project(OneShotExecutionAuthorization),
        direct_session(OneShotExecutionAuthorization),
        direct_task(OneShotExecutionAuthorization),
        direct_execution(OneShotExecutionAuthorization),
    ):
        return True
    if exists(
        ExecutorLaunchIntent,
        direct_project(ExecutorLaunchIntent),
        direct_session(ExecutorLaunchIntent),
        direct_task(ExecutorLaunchIntent),
        direct_execution(ExecutorLaunchIntent),
    ):
        return True
    if exists(OneShotAuthorizationClaim, direct_execution(OneShotAuthorizationClaim)):
        return True
    witness = RequestChangesIssuanceWitness
    witness_scope = []
    if execution_ids:
        witness_scope.append(witness.current_task_execution_id.in_(execution_ids))
        witness_scope.append(witness.source_task_execution_id.in_(execution_ids))
    if session_ids:
        witness_scope.append(witness.source_session_id.in_(session_ids))
    if task_ids:
        witness_scope.append(
            witness.change_set_id.in_(
                db.query(TaskExecutionChangeSet.id).filter(
                    TaskExecutionChangeSet.task_id.in_(task_ids)
                )
            )
        )
    if exists(witness, *witness_scope):
        return True

    workflow_scope = []
    if project_ids:
        workflow_scope.append(WorkflowBudget.project_id.in_(project_ids))
    if session_ids:
        workflow_scope.append(WorkflowBudget.session_id.in_(session_ids))
    if task_ids:
        workflow_scope.append(WorkflowBudget.task_id.in_(task_ids))
    if planning_session_ids:
        workflow_scope.append(
            WorkflowBudget.planning_session_id.in_(planning_session_ids)
        )
    if execution_ids:
        workflow_scope.append(WorkflowBudget.root_task_execution_id.in_(execution_ids))
    workflow_ids = set()
    if workflow_scope:
        workflow_ids.update(
            row[0]
            for row in db.query(WorkflowBudget.workflow_uuid)
            .filter(or_(*workflow_scope))
            .all()
        )
    binding_scope = []
    if execution_ids:
        binding_scope.append(
            WorkflowTaskExecutionBinding.task_execution_id.in_(execution_ids)
        )
    if workflow_ids:
        binding_scope.append(
            WorkflowTaskExecutionBinding.workflow_uuid.in_(workflow_ids)
        )
    if exists(WorkflowBudget, *workflow_scope):
        return True
    if exists(WorkflowTaskExecutionBinding, *binding_scope):
        return True
    reservation_scope = []
    if execution_ids:
        reservation_scope.append(
            ProviderRequestReservation.task_execution_id.in_(execution_ids)
        )
    if workflow_ids:
        reservation_scope.append(
            ProviderRequestReservation.workflow_uuid.in_(workflow_ids)
        )
    return exists(ProviderRequestReservation, *reservation_scope)


def require_no_retained_execution_evidence(db: Session, **scope) -> None:
    if retained_execution_evidence_exists(db, **scope):
        raise RetainedExecutionEvidenceConflict(RETAINED_EXECUTION_EVIDENCE_CONFLICT)


def resolve_resume_parent(
    db: Session, *, session_id: int, task: Task, allow_active: bool = False
) -> int | None:
    """Return the attempt a Resume of ``task`` continues, or refuse.

    ``None`` means no unfinished attempt exists, so nothing is continued.
    Under enforcement the parent must own an OPEN, unexpired workflow of the
    current policy: Resume spends what is left of it and never opens another.
    ``allow_active`` answers the same question before running work is stopped.
    """

    attempts = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.session_id == session_id, TaskExecution.task_id == task.id
        )
        .order_by(TaskExecution.id.desc())
        .all()
    )
    if not attempts or attempts[0].status == TaskStatus.DONE:
        return None
    if attempts[0].status == TaskStatus.FAILED:
        raise WorkflowLifecycleError("resume_attempt_terminal")
    if attempts[0].status != TaskStatus.CANCELLED and not allow_active:
        raise WorkflowLifecycleError("resume_attempt_active")
    if not enforcement_enabled():
        return attempts[0].id

    for parent in attempts:
        try:
            workflow = resolve_task_execution_workflow(db, parent.id)
        except Exception as exc:
            raise WorkflowLifecycleError("schema_unavailable") from exc
        if workflow is not None:
            break
        if parent.started_at is not None:
            raise WorkflowLifecycleError("resume_attempt_unbudgeted")
    else:
        # Queued but never started: nothing was spent.
        return None
    _require_current_policy_snapshot(workflow)
    if workflow.status != "OPEN":
        raise WorkflowLifecycleError("workflow_closed")
    if workflow.deadline_at <= trusted_utc_now():
        raise WorkflowLifecycleError("workflow_deadline_expired")
    if workflow.reserved_requests >= workflow.max_requests and not task.steps:
        # An accepted Plan can still finish without another request.
        raise WorkflowLifecycleError("provider_request_budget_exhausted")
    invocation = parent.dispatch_invocation
    if isinstance(invocation, dict):
        prompt = _dispatch_prompt(task, invocation.get("prompt_source"))
        if prompt is None or hashlib.sha256(
            prompt.encode("utf-8")
        ).hexdigest() != invocation.get("prompt_sha256"):
            raise WorkflowLifecycleError("task_prompt_reference_changed")
    return parent.id


def require_binding_outcome(
    outcome: BudgetOutcome | None,
    *,
    binding_kind: BindingKind | str,
) -> None:
    """Require the expected durable binding before an attempt can be published."""

    if not enforcement_enabled():
        return
    if outcome is BudgetOutcome.COMMIT_UNCERTAIN:
        # The caller may proceed to the durable publisher, which retries the
        # same T2 identity. Uncertainty is recoverable and must not terminalize
        # the TaskExecution or mint replacement provenance.
        return
    kind = getattr(binding_kind, "value", binding_kind)
    accepted = (
        {BudgetOutcome.CREATED, BudgetOutcome.ALREADY_EXISTS}
        if kind in {BindingKind.ROOT.value, "PLANNING_ROOT"}
        else {BudgetOutcome.BOUND, BudgetOutcome.ALREADY_BOUND}
    )
    if outcome not in accepted:
        value = outcome.value if isinstance(outcome, BudgetOutcome) else "UNAVAILABLE"
        raise WorkflowLifecycleError(f"workflow_binding_failed:{value}")


@dataclass(frozen=True)
class WorkflowRuntimeIdentity:
    """Canonical identity a runtime carries; built only from durable rows."""

    workflow_uuid: str
    workflow_kind: str
    session_id: int | None = None
    session_instance_id: str | None = None
    task_id: int | None = None
    task_execution_id: int | None = None
    planning_session_id: int | None = None
    planning_generation_id: str | None = None
    role: str | None = None
    # Input bound of the workflow's own policy; None is the configured bound.
    max_input_bytes: int | None = None


def enforcement_enabled() -> bool:
    return bool(getattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False))


def require_managed_dispatch_contract(task_execution: Any) -> None:
    """Refuse legacy TaskExecution rows at enforced execution boundaries."""

    if not enforcement_enabled():
        return
    if getattr(task_execution, "id", None) is None:
        raise WorkflowLifecycleError("attempt_missing")
    if getattr(task_execution, "dispatch_state", None) is None:
        raise WorkflowLifecycleError("dispatch_contract_required")


def active_policy(kind: WorkflowKind) -> WorkflowBudgetPolicy | None:
    """The configured ENFORCED policy, ``None`` when disabled; invalid raises."""

    if not enforcement_enabled():
        return None
    policy = WorkflowBudgetPolicy(
        policy_id=str(settings.WORKFLOW_BUDGET_POLICY_ID or ""),
        policy_version=_effective_policy_version(),
        workflow_kind=kind,
        max_requests=settings.WORKFLOW_BUDGET_MAX_REQUESTS,
        max_duration_seconds=settings.WORKFLOW_BUDGET_MAX_DURATION_SECONDS,
        enforcement_mode=EnforcementMode.ENFORCED,
    )
    try:
        validate_budget_policy(policy)
    except InvalidBudgetPolicy as exc:
        raise WorkflowLifecycleError("policy_invalid") from exc
    return policy


def _iterative_policy() -> WorkflowBudgetPolicy:
    return WorkflowBudgetPolicy(
        policy_id=ITERATIVE_POLICY_ID,
        # A limit that changes while an attempt runs ends it, also this one.
        policy_version=(
            f"2.i{ITERATIVE_MAX_INPUT_BYTES}"
            f".t{settings.ITERATIVE_EXECUTOR_MAX_INPUT_TOKENS}"
        ),
        workflow_kind=WorkflowKind.TASK_EXECUTION,
        max_requests=settings.ITERATIVE_EXECUTOR_MAX_REQUESTS,
        max_duration_seconds=settings.ITERATIVE_EXECUTOR_MAX_DURATION_SECONDS,
        enforcement_mode=EnforcementMode.ENFORCED,
    )


def _log_outcome(action: str, outcome: BudgetOutcome, **identity: Any) -> None:
    accepted = {
        BudgetOutcome.CREATED,
        BudgetOutcome.ALREADY_EXISTS,
        BudgetOutcome.BOUND,
        BudgetOutcome.ALREADY_BOUND,
        BudgetOutcome.CLOSED,
        BudgetOutcome.ALREADY_CLOSED,
    }
    log = logger.info if outcome in accepted else logger.warning
    log("[WORKFLOW_BUDGET] %s outcome=%s %s", action, outcome.value, identity)


def bind_new_root(
    db: Session,
    task_execution_id: int | None,
    *,
    expected_session_instance_id: str | None = None,
) -> BudgetOutcome | None:
    """A committed attempt that starts a new logical run becomes a root.

    Refused while the Task still has an OPEN, unexpired workflow (a paused or
    resumed run): that attempt stays unbound and the Worker refuses it.
    """

    if not enforcement_enabled() or task_execution_id is None:
        return None
    try:
        policy = active_policy(WorkflowKind.TASK_EXECUTION)
        attempt = db.get(TaskExecution, task_execution_id)
        if attempt is not None and attempt_workflow(db, attempt) == ITERATIVE:
            policy = _iterative_policy()
        result = create_task_execution_workflow(
            db,
            policy,
            root_task_execution_id=task_execution_id,
            exclusive_open_task=True,
            expected_session_instance_id=expected_session_instance_id,
        )
    except Exception as exc:  # preserve an idempotently retryable ambiguous result
        logger.warning("[WORKFLOW_BUDGET] root binding failed: %s", exc)
        if isinstance(exc, WorkflowLifecycleError):
            return None
        return BudgetOutcome.COMMIT_UNCERTAIN
    _log_outcome("bind_root", result.outcome, task_execution_id=task_execution_id)
    return result.outcome


def bind_continuation(
    db: Session,
    task_execution_id: int | None,
    *,
    parent_task_execution_id: int | None,
    binding_kind: BindingKind,
    expected_session_instance_id: str | None = None,
    resumes_paused_parent: bool = False,
) -> BudgetOutcome | None:
    """Inherit the parent attempt's workflow; no parent means no binding."""

    if not enforcement_enabled() or task_execution_id is None:
        return None
    if parent_task_execution_id is None:
        _log_outcome(
            "bind_continuation",
            BudgetOutcome.IDENTITY_CONFLICT,
            task_execution_id=task_execution_id,
            reason="parent_unknown",
        )
        return BudgetOutcome.IDENTITY_CONFLICT
    try:
        result = bind_task_execution_attempt(
            db,
            task_execution_id=task_execution_id,
            parent_task_execution_id=parent_task_execution_id,
            binding_kind=binding_kind,
            expected_session_instance_id=expected_session_instance_id,
            resumes_paused_parent=resumes_paused_parent,
        )
    except Exception as exc:
        logger.warning("[WORKFLOW_BUDGET] continuation binding failed: %s", exc)
        if isinstance(exc, WorkflowLifecycleError):
            return None
        return BudgetOutcome.COMMIT_UNCERTAIN
    _log_outcome(
        "bind_continuation",
        result.outcome,
        task_execution_id=task_execution_id,
        parent_task_execution_id=parent_task_execution_id,
    )
    return result.outcome


def _dispatch_prompt(task: Task, source: Any) -> str | None:
    """Return the persisted Task text a dispatch envelope refers to."""

    if source == "description":
        return (task.description or "").strip()
    if source == "title":
        return (task.title or "").strip()
    return None


def _dispatch_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dispatch_value_sha256(value: Any) -> str:
    """Hash a value with the same canonical encoding as a dispatch envelope."""

    return hashlib.sha256(_dispatch_json(value).encode("utf-8")).hexdigest()


def _valid_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def valid_acceptance_authority(value: Any) -> bool:
    """Validate the bounded, versioned authority object stored in an invocation."""

    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value.get("version") != 1
    ):
        return False
    expected_keys = {
        "version",
        "acceptance_mode",
        "trusted_source_kind",
        "task_description_sha256",
        "promotion_note_sha256",
        "prior_change_set",
    }
    if set(value) != expected_keys or not _valid_sha256(
        value.get("task_description_sha256")
    ):
        return False
    mode = value.get("acceptance_mode")
    source = value.get("trusted_source_kind")
    promotion_digest = value.get("promotion_note_sha256")
    change_set = value.get("prior_change_set")
    if mode == "ordinary":
        return (
            source == "managed_task_prompt"
            and promotion_digest is None
            and change_set is None
        )
    if mode != "request_changes" or source != "operator_task_description":
        return False
    if not _valid_sha256(promotion_digest):
        return False
    if change_set is None:
        return True
    if not isinstance(change_set, dict) or set(change_set) != {
        "change_set_id",
        "task_execution_id",
        "bounded_fields_sha256",
    }:
        return False
    return (
        type(change_set.get("change_set_id")) is int
        and change_set["change_set_id"] > 0
        and type(change_set.get("task_execution_id")) is int
        and change_set["task_execution_id"] > 0
        and _valid_sha256(change_set.get("bounded_fields_sha256"))
    )


def _contains_dispatch_secret(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(part in normalized for part in _DISPATCH_SECRET_KEY_PARTS):
                return True
            if _contains_dispatch_secret(item):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_dispatch_secret(item) for item in value)
    return False


def configure_task_execution_dispatch(
    db: Session,
    *,
    task_execution: TaskExecution,
    session: SessionModel,
    task: Task,
    dispatch_kind: str,
    prompt: str,
    timeout_seconds: int,
    parent_task_execution_id: int | None = None,
    context: dict[str, Any] | None = None,
    planning_backend_override: str | None = None,
    planning_escalation_metadata: dict[str, Any] | None = None,
    continuation_task_id: int | None = None,
    continuation_kind: str | None = None,
    continuation_retry_count: int | None = None,
    resume: dict[str, Any] | None = None,
    acceptance_authority: dict[str, Any] | None = None,
) -> bool:
    """Attach a bounded replay contract before the caller's T1 commit.

    Prompt text is not copied. Only an exact reference to the persisted Task
    description/title is replayable; mutable Task changes are detected by the
    stored digest and permanently refused. Ad-hoc prompts remain
    legacy-unmanaged while enforcement is disabled. ``resume`` marks an
    attempt that continues a paused one and names its checkpoint, if any.
    """

    if (
        dispatch_kind not in _DISPATCH_KINDS
        or not isinstance(session.instance_id, str)
        or not session.instance_id
        or task_execution.session_id != session.id
        or task_execution.task_id != task.id
        or (dispatch_kind == "ROOT" and parent_task_execution_id is not None)
        or (dispatch_kind in {"RETRY", "RECOVERY"} and parent_task_execution_id is None)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds <= 0
    ):
        return False
    source = None
    if prompt == (task.description or "").strip() and prompt:
        source = "description"
    elif prompt == (task.title or "").strip() and prompt:
        source = "title"
    if source is None:
        return False
    if acceptance_authority is not None and not valid_acceptance_authority(
        acceptance_authority
    ):
        return False
    if acceptance_authority is not None and (
        acceptance_authority["acceptance_mode"] == "request_changes"
        and source != "description"
    ):
        return False

    if settings.CONTROLLED_WORKER_IDENTITY_REQUIRED:
        from app.services.orchestration.controlled_worker_identity import (
            CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY,
            ControlledWorkerIdentityError,
            current_controlled_worker_identity_binding,
        )

        dispatch_context = dict(context or {})
        existing_binding = dispatch_context.get(CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY)
        if existing_binding is not None and not isinstance(existing_binding, dict):
            raise WorkflowLifecycleError(
                "controlled Worker identity binding has an invalid shape"
            )
        try:
            binding = current_controlled_worker_identity_binding(
                source_root=settings.WORKER_SOURCE_ROOT,
                runtime_root=settings.RUNTIME_ROOT,
                pin_path=settings.WORKER_CANDIDATE_PIN_PATH,
                pin_protected_root=(
                    settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT
                    or settings.RUNTIME_ROOT
                ),
                expected_node_identity=settings.CONTROLLED_WORKER_NODE_IDENTITY,
                expected_binding=existing_binding,
            )
        except ControlledWorkerIdentityError as exc:
            raise WorkflowLifecycleError(
                "controlled Worker identity verification failed"
            ) from exc
        dispatch_context[CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY] = binding
        context = dispatch_context

    workflow = new_attempt_workflow(db, task, parent_task_execution_id)
    invocation = {
        "version": 1,
        "session_id": session.id,
        "task_id": task.id,
        "queued_event_id": str(uuid.uuid4()),
        "prompt_source": source,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "timeout_seconds": timeout_seconds,
        "context": context,
        "planning_backend_override": planning_backend_override,
        "planning_escalation_metadata": planning_escalation_metadata,
        **(
            {"acceptance_authority": acceptance_authority}
            if acceptance_authority is not None
            else {}
        ),
        **({"resume": resume} if resume is not None else {}),
        **({INVOCATION_KEY: workflow} if workflow != PLAN else {}),
        "continuation": (
            {
                "task_id": continuation_task_id,
                "kind": continuation_kind,
                "retry_count": continuation_retry_count,
            }
            if continuation_kind is not None
            else None
        ),
    }
    try:
        encoded = _dispatch_json(invocation)
    except (TypeError, ValueError):
        return False
    if len(
        encoded.encode("utf-8")
    ) > _DISPATCH_ENVELOPE_MAX_BYTES or _contains_dispatch_secret(invocation):
        return False

    task_execution.dispatch_state = DISPATCH_PENDING_BINDING
    task_execution.dispatch_kind = dispatch_kind
    task_execution.dispatch_session_instance_id = session.instance_id
    task_execution.dispatch_parent_task_execution_id = parent_task_execution_id
    task_execution.dispatch_celery_task_id = str(uuid.uuid4())
    task_execution.dispatch_invocation = invocation
    task_execution.dispatch_invocation_sha256 = dispatch_value_sha256(invocation)
    task_execution.dispatch_lease_owner = None
    task_execution.dispatch_lease_fence = 0
    task_execution.dispatch_lease_expires_at = None
    task_execution.dispatch_publish_attempts = 0
    task_execution.dispatch_next_attempt_at = datetime.now(timezone.utc)
    task_execution.dispatch_last_error = None
    task_execution.dispatch_refusal_reason = None
    task_execution.dispatch_claimed_at = None
    db.flush()
    return True


def has_active_operator_request_changes_review(
    task: Task | None,
    *,
    db: Session | None = None,
    task_execution: TaskExecution | None = None,
) -> bool:
    """Return whether the persisted Task carries an active operator review.

    C1 enters review with ``workspace_status == "changes_requested"`` and a
    nonblank persisted promotion note. Task.status is execution lifecycle
    state: issuance changes it from DONE to PENDING/RUNNING while that review
    remains active. A witness belongs to one issuance and can outlive review,
    so it is deliberately not consulted here. Acceptance-authority validation
    separately requires the persisted Task description and its bound digest.
    """

    if task is None or getattr(task, "workspace_status", None) != "changes_requested":
        return False
    promotion_note = getattr(task, "promotion_note", None)
    if not isinstance(promotion_note, str) or not promotion_note.strip():
        return False
    # Automatic recovery reuses this workspace status and retains old notes.
    # Only a validated managed parent chain with an ordinary acceptance source
    # can disprove that the note belongs to the current operator review.
    if db is not None and task_execution is not None:
        current = task_execution
        seen = {current.id}
        for _ in range(16):
            if current.dispatch_kind != "RECOVERY":
                break
            parent_id = current.dispatch_parent_task_execution_id
            if not isinstance(parent_id, int) or parent_id in seen:
                break
            parent = db.get(TaskExecution, parent_id)
            if (
                parent is None
                or parent.task_id != current.task_id
                or parent.session_id != current.session_id
                or parent.attempt_number >= current.attempt_number
                or parent.status != TaskStatus.FAILED
            ):
                break
            seen.add(parent_id)
            invocation = parent.dispatch_invocation
            if not isinstance(invocation, dict) or (
                invocation.get("session_id") != parent.session_id
                or invocation.get("task_id") != parent.task_id
            ):
                break
            try:
                parent_digest = dispatch_value_sha256(invocation)
            except (TypeError, ValueError):
                break
            if parent_digest != parent.dispatch_invocation_sha256:
                break
            authority = invocation.get("acceptance_authority")
            if authority is not None:
                if not valid_acceptance_authority(authority):
                    break
                return authority["acceptance_mode"] != "ordinary"
            current = parent
    return True


def _dispatch_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _refuse_task_execution_dispatch(
    db: Session, task_execution_id: int, reason: str
) -> None:
    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if execution is None or execution.dispatch_state in {
        DISPATCH_CLAIMED,
        DISPATCH_TERMINAL,
    }:
        return
    execution.dispatch_state = DISPATCH_REFUSED
    execution.dispatch_refusal_reason = reason[:255]
    execution.dispatch_last_error = reason[:1000]
    execution.dispatch_lease_owner = None
    execution.dispatch_lease_expires_at = None
    db.commit()


def _defer_task_execution_dispatch(
    db: Session, task_execution_id: int, reason: str
) -> None:
    """Keep transient binding/DB failures recoverable with bounded backoff."""

    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if execution is None or execution.dispatch_state not in {
        DISPATCH_PENDING_BINDING,
        DISPATCH_READY,
    }:
        db.rollback()
        return
    execution.dispatch_last_error = reason[:1000]
    execution.dispatch_next_attempt_at = _dispatch_now() + timedelta(
        seconds=_DISPATCH_RETRY_BASE_SECONDS
    )
    db.commit()


def _dispatch_replay_arguments(
    db: Session, execution: TaskExecution
) -> tuple[dict[str, Any] | None, str | None]:
    invocation = execution.dispatch_invocation
    if not isinstance(invocation, dict):
        return None, "invocation_missing"
    try:
        canonical = _dispatch_json(invocation).encode("utf-8")
    except (TypeError, ValueError):
        return None, "invocation_invalid"
    if hashlib.sha256(canonical).hexdigest() != execution.dispatch_invocation_sha256:
        return None, "invocation_digest_mismatch"
    if (
        invocation.get("version") != 1
        or invocation.get("session_id") != execution.session_id
        or invocation.get("task_id") != execution.task_id
        or execution.dispatch_kind not in _DISPATCH_KINDS
        or not execution.dispatch_session_instance_id
        or not execution.dispatch_celery_task_id
    ):
        return None, "dispatch_identity_mismatch"
    session = (
        db.query(SessionModel).filter(SessionModel.id == execution.session_id).first()
    )
    task = db.query(Task).filter(Task.id == execution.task_id).first()
    if session is None or task is None or session.deleted_at is not None:
        return None, "session_or_task_missing"
    if session.instance_id != execution.dispatch_session_instance_id:
        return None, "session_generation_changed"
    if execution.status != TaskStatus.PENDING:
        return None, "attempt_not_pending"
    session_task_link = (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == execution.session_id,
            SessionTask.task_id == execution.task_id,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )
    if (
        task.status != TaskStatus.PENDING
        or session_task_link is None
        or session_task_link.status != TaskStatus.PENDING
    ):
        return None, "task_or_session_task_not_pending"
    if execution.dispatch_kind in {"RETRY", "RECOVERY"}:
        parent = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == execution.dispatch_parent_task_execution_id)
            .first()
        )
        if (
            parent is None
            or parent.session_id != execution.session_id
            or parent.task_id != execution.task_id
            or parent.attempt_number >= execution.attempt_number
        ):
            return None, "explicit_parent_identity_invalid"
    exact_continuation = (
        session.continuation_task_execution_id == execution.id
        and session.continuation_task_id is not None
    )
    continuation = invocation.get("continuation")
    if execution.dispatch_kind == "RECOVERY" or exact_continuation:
        if session.status not in {"recovering", "retry_pending"}:
            return None, f"recovery_session_not_runnable:{session.status}"
        if not exact_continuation:
            return None, "continuation_identity_missing"
        if (
            session.continuation_task_id != execution.task_id
            or session.continuation_task_execution_id != execution.id
        ):
            return None, "continuation_marker_changed"
        current_continuation = {
            "task_id": session.continuation_task_id,
            "kind": session.continuation_kind,
            "retry_count": session.continuation_retry_count,
        }
        # The envelope pins the continuation authorized at T1. A later
        # Celery-retry or capacity wait on this exact attempt is a separate
        # lifecycle-authorized marker; it may supersede only the continuation
        # metadata, never the execution-bearing invocation.
        if (
            continuation is not None
            and continuation != current_continuation
            and not (
                continuation.get("task_id") == current_continuation["task_id"]
                and current_continuation["kind"] in _SAME_ATTEMPT_CONTINUATION_KINDS
            )
        ):
            return None, "continuation_marker_changed"
        continuation = current_continuation
    elif session.status not in {"pending", "running"}:
        return None, f"session_not_runnable:{session.status}"
    recovery_identity = execution.dispatch_kind == "RECOVERY" or (
        isinstance(continuation, dict)
        and continuation.get("kind") == "automatic_recovery"
    )
    if recovery_identity and has_active_operator_request_changes_review(
        task, db=db, task_execution=execution
    ):
        return None, "request_changes_review_active"
    prompt = _dispatch_prompt(task, invocation.get("prompt_source"))
    if prompt is None or hashlib.sha256(
        prompt.encode("utf-8")
    ).hexdigest() != invocation.get("prompt_sha256"):
        return None, "task_prompt_reference_changed"
    authority_present = "acceptance_authority" in invocation
    authority = invocation.get("acceptance_authority")
    if authority_present:
        if not valid_acceptance_authority(authority):
            return None, "acceptance_authority_invalid"
        if authority["task_description_sha256"] != dispatch_value_sha256(
            task.description
        ):
            return None, "acceptance_task_description_changed"
        if authority["acceptance_mode"] == "request_changes":
            if (
                task.workspace_status
                not in {
                    "changes_requested",
                    "isolated",
                    "in_progress",
                }
                or not isinstance(task.promotion_note, str)
                or not task.promotion_note.strip()
                or authority["promotion_note_sha256"]
                != dispatch_value_sha256(task.promotion_note)
            ):
                return None, "acceptance_request_changes_source_changed"
            from app.services.tasks.service import TaskService

            try:
                TaskService(db).verify_request_changes_issuance_witness(
                    task=task,
                    task_execution=execution,
                )
            except ValueError as exc:
                return None, str(exc)
        elif task.workspace_status == "changes_requested":
            return None, "acceptance_authority_mode_conflicts_with_review"
    elif (
        execution.dispatch_kind != "RECOVERY"
        and task.workspace_status == "changes_requested"
    ):
        return None, "acceptance_authority_missing_for_request_changes"
    if _contains_dispatch_secret(invocation):
        return None, "invocation_contains_secret_field"

    args: dict[str, Any] = {
        "session_id": execution.session_id,
        "task_id": execution.task_id,
        "prompt": prompt,
        "timeout_seconds": invocation.get("timeout_seconds"),
        "expected_session_instance_id": execution.dispatch_session_instance_id,
        "task_execution_id": execution.id,
        "queued_event_id": invocation.get("queued_event_id"),
        "context": invocation.get("context"),
        "planning_backend_override": invocation.get("planning_backend_override"),
        "planning_escalation_metadata": invocation.get("planning_escalation_metadata"),
    }
    checkpoint_name = (invocation.get("resume") or {}).get("checkpoint_name")
    if checkpoint_name:
        args["resume_checkpoint_name"] = checkpoint_name
    if settings.CONTROLLED_WORKER_IDENTITY_REQUIRED:
        from app.services.orchestration.controlled_worker_identity import (
            CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY,
            verify_controlled_worker_identity,
        )

        dispatch_context = args.get("context")
        expected_binding = (
            dispatch_context.get(CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY)
            if isinstance(dispatch_context, dict)
            else None
        )
        if not isinstance(expected_binding, dict):
            return None, "controlled_worker_identity_binding_missing"
        evidence = verify_controlled_worker_identity(
            source_root=settings.WORKER_SOURCE_ROOT,
            runtime_root=settings.RUNTIME_ROOT,
            pin_path=settings.WORKER_CANDIDATE_PIN_PATH,
            pin_protected_root=(
                settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT or settings.RUNTIME_ROOT
            ),
            expected_node_identity=settings.CONTROLLED_WORKER_NODE_IDENTITY,
            expected_binding=expected_binding,
        )
        if not evidence.identity_verified:
            reason = (
                evidence.reasons[0]
                if evidence.reasons
                else "worker_identity_unverified"
            )
            return None, f"controlled_worker_identity_binding_refused:{reason}"
    if continuation:
        args.update(
            {
                "continuation_task_id": continuation.get("task_id"),
                "continuation_kind": continuation.get("kind"),
                "continuation_retry_count": continuation.get("retry_count"),
            }
        )
    return args, None


def _dispatch_delivery_retries(args: dict[str, Any]) -> int:
    """Return the Celery transport retry counter for a managed delivery.

    A same-attempt continuation was first published by ``Task.retry``, which
    stamps ``request.retries + 1``; the Session marker stores that same value
    and the E3 and capacity budgets read it back from ``request.retries``. A
    republication carries the marker count, so it neither resets nor consumes
    a retry. Same-attempt kinds reach ``args`` only from the exact marker. Any
    other managed delivery (ROOT, fresh automatic recovery) starts at zero.
    """

    if args.get("continuation_kind") in _SAME_ATTEMPT_CONTINUATION_KINDS:
        return args["continuation_retry_count"]
    return 0


def managed_continuation_retry_arguments(
    db: Session, execution: TaskExecution
) -> tuple[dict[str, Any] | None, str | None]:
    """Return the durable invocation for a same-attempt Celery retry.

    Call after ``schedule_continuation`` has been flushed and before it is
    committed. The kwargs are the same ones E8 republishes, so a managed retry
    never inherits mutable Celery request kwargs. A refusal reason means the
    caller must not publish.
    """

    if execution.dispatch_state != DISPATCH_READY:
        return None, "dispatch_not_ready"
    args, reason = _dispatch_replay_arguments(db, execution)
    if reason:
        return None, reason
    if args.get("continuation_kind") is None:
        return None, "continuation_identity_missing"
    try:
        validate_existing_dispatch_binding(
            db,
            task_execution=execution,
            session_instance_id=execution.dispatch_session_instance_id,
        )
    except WorkflowLifecycleError as exc:
        return None, exc.reason
    return args, None


def _ensure_task_execution_dispatch_ready(
    db: Session, task_execution_id: int
) -> tuple[bool, str | None]:
    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if execution is None or execution.dispatch_state not in {
        DISPATCH_PENDING_BINDING,
        DISPATCH_READY,
    }:
        return False, "dispatch_not_pending"
    if execution.dispatch_state == DISPATCH_READY:
        _, reason = _dispatch_replay_arguments(db, execution)
        if reason:
            _refuse_task_execution_dispatch(db, execution.id, reason)
            return False, reason
        try:
            validate_existing_dispatch_binding(
                db,
                task_execution=execution,
                session_instance_id=execution.dispatch_session_instance_id,
            )
        except WorkflowLifecycleError as exc:
            _refuse_task_execution_dispatch(db, execution.id, exc.reason)
            return False, exc.reason
        return True, None

    _, replay_error = _dispatch_replay_arguments(db, execution)
    if replay_error:
        _refuse_task_execution_dispatch(db, execution.id, replay_error)
        return False, replay_error
    try:
        # Release the ORM read transaction before R3A takes its independent
        # BEGIN IMMEDIATE connection. The R3A service remains the sole owner
        # of that write transaction.
        db.rollback()
        if enforcement_enabled():
            if execution.dispatch_kind == "ROOT":
                outcome = bind_new_root(
                    db,
                    execution.id,
                    expected_session_instance_id=execution.dispatch_session_instance_id,
                )
                if outcome is BudgetOutcome.COMMIT_UNCERTAIN:
                    _defer_task_execution_dispatch(
                        db, execution.id, "workflow_binding_commit_uncertain"
                    )
                    return False, "workflow_binding_commit_uncertain"
                require_binding_outcome(outcome, binding_kind="ROOT")
            else:
                kind = (
                    BindingKind.RETRY
                    if execution.dispatch_kind == "RETRY"
                    else BindingKind.RECOVERY
                )
                outcome = bind_continuation(
                    db,
                    execution.id,
                    parent_task_execution_id=execution.dispatch_parent_task_execution_id,
                    binding_kind=kind,
                    expected_session_instance_id=execution.dispatch_session_instance_id,
                    resumes_paused_parent=bool(
                        execution.dispatch_invocation.get("resume")
                    ),
                )
                if outcome is BudgetOutcome.COMMIT_UNCERTAIN:
                    _defer_task_execution_dispatch(
                        db, execution.id, "workflow_binding_commit_uncertain"
                    )
                    return False, "workflow_binding_commit_uncertain"
                require_binding_outcome(outcome, binding_kind=kind.value)
        from app.services.orchestration.lifecycle.transitions import (
            begin_atomic_claim_transaction,
        )

        begin_atomic_claim_transaction(db)
        db.expire_all()
        execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.id == task_execution_id,
                TaskExecution.status == TaskStatus.PENDING,
                TaskExecution.dispatch_state == DISPATCH_PENDING_BINDING,
            )
            .first()
        )
        if execution is None:
            return False, "attempt_changed_before_ready"
        _, replay_error = _dispatch_replay_arguments(db, execution)
        if replay_error:
            _refuse_task_execution_dispatch(db, execution.id, replay_error)
            return False, replay_error
        validate_existing_dispatch_binding(
            db,
            task_execution=execution,
            session_instance_id=execution.dispatch_session_instance_id,
        )
        execution.dispatch_state = DISPATCH_READY
        execution.dispatch_next_attempt_at = _dispatch_now()
        db.commit()
        return True, None
    except WorkflowLifecycleError as exc:
        db.rollback()
        _refuse_task_execution_dispatch(db, task_execution_id, exc.reason)
        return False, exc.reason
    except Exception as exc:
        db.rollback()
        # Preserve PENDING_BINDING on transient/schema errors. The next
        # maintenance pass retries the same TE and idempotent R3A operation.
        logger.warning(
            "[TASK_DISPATCH] binding/reconciliation failed task_execution_id=%s error=%s",
            task_execution_id,
            exc.__class__.__name__,
        )
        _defer_task_execution_dispatch(
            db,
            task_execution_id,
            f"binding_reconciliation_error:{exc.__class__.__name__}",
        )
        return False, "binding_reconciliation_error"


def _dispatch_retry_delay(attempt: int) -> timedelta:
    seconds = min(
        _DISPATCH_RETRY_BASE_SECONDS * (2 ** min(max(attempt - 1, 0), 4)),
        _DISPATCH_RETRY_MAX_SECONDS,
    )
    return timedelta(seconds=seconds)


def _report_undelivered_work(
    db: Session, execution: TaskExecution, *, error: str | None, attempt: int
) -> None:
    """Show on the Session why queued work has not started; claiming clears it."""

    if error is None and attempt < 2:
        return
    session = db.get(SessionModel, execution.session_id)
    if (
        session is None
        or session.status != "running"
        or session.instance_id != execution.dispatch_session_instance_id
    ):
        return
    problem = (
        f"could not be handed to a Worker ({error})"
        if error
        else "was handed over, but no Worker has started it yet"
    )
    session.last_alert_level = "warning"
    session.last_alert_message = (
        f"Queued work {problem}. Delivery is retried automatically; "
        "Stop ends the attempt."
    )
    session.last_alert_at = datetime.now(timezone.utc)


def _publish_one_task_execution_dispatch(
    db: Session,
    task_execution_id: int,
    *,
    publisher: Any = None,
) -> dict[str, Any]:
    ready, reason = _ensure_task_execution_dispatch_ready(db, task_execution_id)
    if not ready:
        execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == task_execution_id)
            .first()
        )
        state = (
            "refused"
            if execution is not None and execution.dispatch_state == DISPATCH_REFUSED
            else "not_ready"
        )
        db.rollback()
        return {
            "task_execution_id": task_execution_id,
            "state": state,
            "reason": reason,
        }

    if publisher is None:
        return {
            "task_execution_id": task_execution_id,
            "state": "publisher_unconfigured",
            "reason": "dispatch_publisher_not_supplied",
        }

    from app.services.orchestration.lifecycle.transitions import (
        begin_atomic_claim_transaction,
    )

    begin_atomic_claim_transaction(db)
    now = _dispatch_now()
    lease_owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
    execution = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.id == task_execution_id,
            TaskExecution.status == TaskStatus.PENDING,
            TaskExecution.dispatch_state == DISPATCH_READY,
            or_(
                TaskExecution.dispatch_next_attempt_at.is_(None),
                TaskExecution.dispatch_next_attempt_at <= now,
            ),
            or_(
                TaskExecution.dispatch_lease_owner.is_(None),
                TaskExecution.dispatch_lease_expires_at <= now,
            ),
        )
        .first()
    )
    if execution is None:
        db.rollback()
        return {"task_execution_id": task_execution_id, "state": "not_due"}
    previous_fence = execution.dispatch_lease_fence or 0
    updated = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.id == task_execution_id,
            TaskExecution.status == TaskStatus.PENDING,
            TaskExecution.dispatch_state == DISPATCH_READY,
            TaskExecution.dispatch_lease_fence == previous_fence,
            or_(
                TaskExecution.dispatch_lease_owner.is_(None),
                TaskExecution.dispatch_lease_expires_at <= now,
            ),
        )
        .update(
            {
                TaskExecution.dispatch_lease_owner: lease_owner,
                TaskExecution.dispatch_lease_fence: previous_fence + 1,
                TaskExecution.dispatch_lease_expires_at: now
                + timedelta(seconds=_DISPATCH_LEASE_SECONDS),
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        return {"task_execution_id": task_execution_id, "state": "lease_contended"}
    fence = previous_fence + 1
    execution.dispatch_publish_attempts = (execution.dispatch_publish_attempts or 0) + 1
    attempt = execution.dispatch_publish_attempts
    db.commit()

    db.expire_all()
    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    args, replay_error = _dispatch_replay_arguments(db, execution)
    if replay_error:
        _refuse_task_execution_dispatch(db, task_execution_id, replay_error)
        return {
            "task_execution_id": task_execution_id,
            "state": "refused",
            "reason": replay_error,
        }
    try:
        publisher(
            kwargs=args,
            task_id=execution.dispatch_celery_task_id,
            retries=_dispatch_delivery_retries(args),
        )
        outcome = "published_unclaimed"
        error = None
    except Exception as exc:
        outcome = "publish_error"
        error = f"publisher_error:{exc.__class__.__name__}"

    # The broker call is outside SQLite. Fencing prevents an expired publisher
    # from overwriting a newer lease or the Worker claim.
    db.expire_all()
    current = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.id == task_execution_id,
            TaskExecution.dispatch_state == DISPATCH_READY,
            TaskExecution.dispatch_lease_owner == lease_owner,
            TaskExecution.dispatch_lease_fence == fence,
        )
        .first()
    )
    if current is not None:
        current.dispatch_last_error = error
        current.dispatch_next_attempt_at = now + _dispatch_retry_delay(attempt)
        current.dispatch_lease_owner = None
        current.dispatch_lease_expires_at = None
        _report_undelivered_work(db, current, error=error, attempt=attempt)
        db.commit()
    else:
        db.rollback()
    return {"task_execution_id": task_execution_id, "state": outcome, "fence": fence}


def reconcile_task_execution_dispatches(
    db: Session,
    *,
    limit: int = 50,
    task_execution_id: int | None = None,
    publisher: Any = None,
) -> dict[str, Any]:
    """Recover a bounded batch of exact pending attempts using durable identity."""

    if limit <= 0:
        return {"inspected_count": 0, "results": []}
    now = _dispatch_now()
    query = db.query(TaskExecution.id).filter(
        TaskExecution.status == TaskStatus.PENDING,
        TaskExecution.dispatch_state.in_([DISPATCH_PENDING_BINDING, DISPATCH_READY]),
        or_(
            TaskExecution.dispatch_next_attempt_at.is_(None),
            TaskExecution.dispatch_next_attempt_at <= now,
        ),
        or_(
            TaskExecution.dispatch_lease_owner.is_(None),
            TaskExecution.dispatch_lease_expires_at <= now,
        ),
    )
    if task_execution_id is not None:
        query = query.filter(TaskExecution.id == task_execution_id)
    ids = [row[0] for row in query.order_by(TaskExecution.id).limit(limit).all()]
    db.rollback()
    results = [
        _publish_one_task_execution_dispatch(db, execution_id, publisher=publisher)
        for execution_id in ids
    ]
    return {
        "inspected_count": len(ids),
        "published_count": sum(
            item["state"] == "published_unclaimed" for item in results
        ),
        "refused_count": sum(item["state"] == "refused" for item in results),
        "error_count": sum(
            item["state"] == "publish_error"
            or (item["state"] == "not_ready" and item.get("reason") is not None)
            for item in results
        ),
        "results": results,
    }


def publish_task_execution_dispatch(
    db: Session,
    task_execution_id: int,
    *,
    publisher: Any = None,
) -> dict[str, Any]:
    """Run the normal T2–T5 path for an already committed TaskExecution."""
    if task_execution_id is None:
        return {
            "task_execution_id": None,
            "state": "not_managed",
        }
    result = reconcile_task_execution_dispatches(
        db,
        limit=1,
        task_execution_id=task_execution_id,
        publisher=publisher,
    )
    if not result["results"]:
        return {"task_execution_id": task_execution_id, "state": "not_due"}
    return result["results"][0]


def publisher_from_delay(delay_function: Any) -> Any:
    """Adapt an injected Celery ``.delay`` hook for deterministic callers/tests."""

    task = getattr(delay_function, "__self__", None)
    apply_async = getattr(task, "apply_async", None)
    if callable(apply_async):
        return apply_async

    def _injected_publisher(*, kwargs: dict[str, Any], task_id: str, retries: int = 0):
        # A delay-only test double has no transport options to carry.
        return delay_function(**kwargs)

    return _injected_publisher


def publisher_from_task(task: Any) -> Any:
    """Adapt a Celery task object or deterministic delay-only test double."""

    apply_async = getattr(task, "apply_async", None)
    if callable(apply_async):
        return apply_async
    delay = getattr(task, "delay", None)
    if callable(delay):
        return publisher_from_delay(delay)
    return None


def close_task_workflow(
    db: Session, task_execution_id: int | None, *, reason: str
) -> BudgetOutcome | None:
    """Close the attempt's workflow at an authoritative terminal boundary.

    Refused (``ATTEMPT_ACTIVE``) while any bound attempt is still pending or
    running. Closing never refunds reservations or removes evidence.
    """

    if not enforcement_enabled() or task_execution_id is None:
        return None
    try:
        workflow = resolve_task_execution_workflow(db, task_execution_id)
        if workflow is None:
            return None
        result = close_workflow(db, workflow.workflow_uuid, require_quiescent=True)
    except Exception as exc:
        logger.warning("[WORKFLOW_BUDGET] closure failed: %s", exc)
        return None
    _log_outcome(
        "close", result.outcome, task_execution_id=task_execution_id, reason=reason
    )
    return result.outcome


def close_session_workflows(
    db: Session, session_id: int | None, *, reason: str
) -> dict[str, BudgetOutcome]:
    """Close every OPEN Task workflow of a stopped/cancelled Session."""

    if not enforcement_enabled() or session_id is None:
        return {}
    outcomes: dict[str, BudgetOutcome] = {}
    try:
        for workflow_uuid in open_session_workflow_uuids(db, session_id):
            result = close_workflow(db, workflow_uuid, require_quiescent=True)
            outcomes[workflow_uuid] = result.outcome
            _log_outcome(
                "close_session",
                result.outcome,
                session_id=session_id,
                workflow_uuid=workflow_uuid,
                reason=reason,
            )
    except Exception as exc:
        logger.warning("[WORKFLOW_BUDGET] session closure failed: %s", exc)
    return outcomes


def require_dispatch_identity(
    db: Session,
    *,
    task_execution: Any,
    session_instance_id: str | None,
) -> WorkflowRuntimeIdentity | None:
    """Worker admission: the attempt must own an OPEN workflow of this generation.

    Disabled returns ``None`` with no database access. Enabled raises
    ``WorkflowLifecycleError`` instead of falling back to legacy mode.
    """

    if not enforcement_enabled():
        return None
    active_policy(WorkflowKind.TASK_EXECUTION)
    task_execution_id = getattr(task_execution, "id", None)
    if task_execution_id is None:
        raise WorkflowLifecycleError("attempt_missing")
    try:
        binding = resolve_task_execution_binding(db, task_execution_id)
        workflow = resolve_task_execution_workflow(db, task_execution_id)
    except Exception as exc:
        raise WorkflowLifecycleError("schema_unavailable") from exc
    if binding is None or workflow is None:
        raise WorkflowLifecycleError("attempt_unbound")
    _require_current_policy_snapshot(workflow)
    if workflow.status != "OPEN":
        raise WorkflowLifecycleError("workflow_closed")
    if workflow.deadline_at <= trusted_utc_now():
        raise WorkflowLifecycleError("workflow_deadline_expired")
    if (
        binding.session_id != getattr(task_execution, "session_id", None)
        or binding.task_id != getattr(task_execution, "task_id", None)
        or binding.attempt_number != getattr(task_execution, "attempt_number", None)
    ):
        raise WorkflowLifecycleError("attempt_identity_mismatch")
    if not session_instance_id or binding.session_instance_id != session_instance_id:
        raise WorkflowLifecycleError("session_generation_mismatch")
    return WorkflowRuntimeIdentity(
        workflow_uuid=workflow.workflow_uuid,
        workflow_kind=workflow.workflow_kind,
        session_id=binding.session_id,
        session_instance_id=binding.session_instance_id,
        task_id=binding.task_id,
        task_execution_id=binding.task_execution_id,
        max_input_bytes=(
            ITERATIVE_MAX_INPUT_BYTES
            if workflow.policy_id == ITERATIVE_POLICY_ID
            else None
        ),
    )


def validate_existing_dispatch_binding(
    db: Session,
    *,
    task_execution: Any,
    session_instance_id: str | None,
) -> WorkflowRuntimeIdentity | None:
    """Validate any existing R3A binding even when global enforcement is off.

    Disabled mode keeps unbound legacy execution compatible. A managed attempt
    that already owns a workflow may never use disabled mode to bypass a
    closed, expired, or generation-mismatched workflow.
    """

    if enforcement_enabled():
        return require_dispatch_identity(
            db,
            task_execution=task_execution,
            session_instance_id=session_instance_id,
        )
    task_execution_id = getattr(task_execution, "id", None)
    if task_execution_id is None:
        return None
    try:
        binding = resolve_task_execution_binding(db, task_execution_id)
        if binding is None:
            return None
        workflow = resolve_task_execution_workflow(db, task_execution_id)
    except WorkflowBudgetSchemaUnavailable as exc:
        # Enforcement-disabled operation retains the pre-R3A legacy path. The
        # R3A schema may be absent in offline/legacy databases, so absence of
        # that optional policy subsystem cannot block dispatch. When the
        # schema is available, any existing binding is still validated below.
        logger.debug(
            "[WORKFLOW_BUDGET] disabled binding lookup unavailable: %s",
            exc.__class__.__name__,
        )
        return None
    except Exception as exc:
        raise WorkflowLifecycleError("workflow_binding_unavailable") from exc
    if workflow is None or workflow.status != "OPEN":
        raise WorkflowLifecycleError("workflow_closed")
    if workflow.deadline_at <= trusted_utc_now():
        raise WorkflowLifecycleError("workflow_deadline_expired")
    if (
        binding.session_id != getattr(task_execution, "session_id", None)
        or binding.task_id != getattr(task_execution, "task_id", None)
        or binding.attempt_number != getattr(task_execution, "attempt_number", None)
        or not session_instance_id
        or binding.session_instance_id != session_instance_id
    ):
        raise WorkflowLifecycleError("session_generation_mismatch")
    return WorkflowRuntimeIdentity(
        workflow_uuid=workflow.workflow_uuid,
        workflow_kind=workflow.workflow_kind,
        session_id=binding.session_id,
        session_instance_id=binding.session_instance_id,
        task_id=binding.task_id,
        task_execution_id=binding.task_execution_id,
    )


def attach_workflow_identity(
    runtime: Any, identity: WorkflowRuntimeIdentity | None, role: Any
) -> None:
    """Give a runtime its role-scoped identity; legacy runtimes are untouched."""

    # Only a durable-row identity is attached; mocks or foreign objects are not.
    if not isinstance(identity, WorkflowRuntimeIdentity) or runtime is None:
        return
    role_name = getattr(role, "value", role)
    runtime.workflow_identity = replace(
        identity, role=str(role_name) if role_name else None
    )


def propagate_workflow_identity(parent: Any, child: Any, role: Any) -> None:
    """A derived runtime (repair, fallback) keeps its parent attempt's identity."""

    if child is None or child is parent:
        return
    attach_workflow_identity(child, getattr(parent, "workflow_identity", None), role)


# Interactive Planning runs synchronously under one claimed PlanningSession
# generation; the scope carries that identity into ``invoke_runtime_prompt``
# for both Protocol v1 synthesis and Protocol v2 stage providers.
_PLANNING_IDENTITY: ContextVar[WorkflowRuntimeIdentity | None] = ContextVar(
    "planning_workflow_identity", default=None
)


def current_planning_identity() -> WorkflowRuntimeIdentity | None:
    return _PLANNING_IDENTITY.get()


@contextmanager
def planning_identity_scope(
    identity: WorkflowRuntimeIdentity | None,
) -> Iterator[None]:
    token = _PLANNING_IDENTITY.set(identity)
    try:
        yield
    finally:
        _PLANNING_IDENTITY.reset(token)


def bind_planning_root(
    db: Session, planning_session_id: int | None
) -> BudgetOutcome | None:
    """A committed PlanningSession generation owns one PLANNING_SESSION workflow."""

    if not enforcement_enabled() or planning_session_id is None:
        return None
    try:
        policy = active_policy(WorkflowKind.PLANNING_SESSION)
        result = create_planning_session_workflow(
            db, policy, planning_session_id=planning_session_id
        )
    except Exception as exc:
        logger.warning("[WORKFLOW_BUDGET] planning root failed: %s", exc)
        return None
    _log_outcome(
        "bind_planning_root", result.outcome, planning_session_id=planning_session_id
    )
    return result.outcome


def require_planning_identity(
    db: Session, planning_session_id: int, generation_id: str | None
) -> WorkflowRuntimeIdentity | None:
    """Processing admission for one claimed PlanningSession generation."""

    if not enforcement_enabled():
        return None
    active_policy(WorkflowKind.PLANNING_SESSION)
    try:
        workflow = resolve_planning_session_workflow(db, planning_session_id)
    except Exception as exc:
        raise WorkflowLifecycleError("schema_unavailable") from exc
    if workflow is None:
        raise WorkflowLifecycleError("planning_unbound")
    _require_current_policy_snapshot(workflow)
    if workflow.status != "OPEN":
        raise WorkflowLifecycleError("workflow_closed")
    if workflow.deadline_at <= trusted_utc_now():
        raise WorkflowLifecycleError("workflow_deadline_expired")
    current = (
        db.query(PlanningSession.generation_id)
        .filter(PlanningSession.id == planning_session_id)
        .scalar()
    )
    if not generation_id or current != generation_id:
        raise WorkflowLifecycleError("planning_generation_mismatch")
    return WorkflowRuntimeIdentity(
        workflow_uuid=workflow.workflow_uuid,
        workflow_kind=workflow.workflow_kind,
        planning_session_id=planning_session_id,
        planning_generation_id=generation_id,
    )


def close_planning_workflow(
    db: Session, planning_session_id: int | None, *, reason: str
) -> None:
    """Close the current generation's workflow at a terminal Planning boundary."""

    if not enforcement_enabled() or planning_session_id is None:
        return
    try:
        workflow = resolve_planning_session_workflow(db, planning_session_id)
        if workflow is None:
            return
        result = close_workflow(db, workflow.workflow_uuid)
    except Exception as exc:
        logger.warning("[WORKFLOW_BUDGET] planning closure failed: %s", exc)
        return
    _log_outcome(
        "close_planning",
        result.outcome,
        planning_session_id=planning_session_id,
        reason=reason,
    )
