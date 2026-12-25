"""Celery Worker Tasks

Background task processing for the orchestrator.
Implements multi-step orchestration workflow:
PLANNING → EXECUTING (step-by-step) → DEBUGGING (on failure) → DONE
"""

import os
import logging
import json
import hashlib
import uuid
import asyncio
from pathlib import Path
from typing import Optional, Dict, Any
from datetime import datetime, timedelta, timezone
from app.celery_app import celery_app
from app.models import (
    LogEntry,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
    Project,
)
from app.database import get_db_session
from app.services.workspace.control_state_paths import (
    control_state_of,
    project_control_state_location,
)
from app.services import (
    create_agent_runtime,
    build_task_subfolder_name,
    get_session_or_404,
)
from app.config import settings
from app.services.orchestration.controlled_worker_identity import (
    CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY,
    verify_controlled_worker_identity,
)
from app.services.orchestration.worker_boundary import (
    WorkerBoundaryViolation,
    provider_free_stored_plan_context_matches,
)
from app.services.execution.process_identity import current_worker_identity
from app.services.execution.workflow_lifecycle import (
    attach_workflow_identity,
    close_task_workflow,
    dispatch_value_sha256,
    has_active_operator_request_changes_review,
    managed_continuation_retry_arguments,
    require_dispatch_identity,
    valid_acceptance_authority,
)


def _runtime_worker_identity() -> tuple[str, str, str, int]:
    """Return the shared PID-reuse-safe worker identity."""

    return current_worker_identity()


def _matching_worker_boot_manifest(
    identity_dir: Path, process: Any
) -> tuple[Any, str | None]:
    """Load only a boot manifest that is tied to this process or its parent."""

    if process is None:
        return None, None
    parent = (
        _capture_process_identity(process.ppid)
        if getattr(process, "ppid", None)
        else None
    )
    ranked: list[tuple[int, Any, str]] = []
    for path in identity_dir.glob("worker-*.json"):
        if path.is_symlink():
            continue
        try:
            raw = path.read_bytes()
            manifest = _WorkerBootIdentityManifest.from_dict(json.loads(raw))
        except Exception:
            continue
        if manifest.linux_boot_id != process.linux_boot_id:
            continue
        if (
            manifest.worker_pid == process.pid
            and manifest.worker_start_ticks == process.start_ticks
        ):
            ranked.append((0, manifest, hashlib.sha256(raw).hexdigest()))
            continue
        if (
            parent is not None
            and manifest.worker_pid == parent.pid
            and manifest.worker_start_ticks == parent.start_ticks
            and manifest.linux_boot_id == parent.linux_boot_id
        ):
            ranked.append((1, manifest, hashlib.sha256(raw).hexdigest()))
            continue
        child_match = any(
            isinstance(child, dict)
            and child.get("pid") == process.pid
            and child.get("start_ticks") == process.start_ticks
            and child.get("linux_boot_id") == process.linux_boot_id
            for child in manifest.worker_children
        )
        if child_match:
            ranked.append((2, manifest, hashlib.sha256(raw).hexdigest()))
    if not ranked:
        return None, None
    best_rank = min(item[0] for item in ranked)
    best = [item for item in ranked if item[0] == best_rank]
    if len(best) != 1:
        return None, None
    return best[0][1].to_dict(), best[0][2]


def _invocation_worker_evidence() -> tuple[
    Any,
    str | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    list[dict[str, Any]] | None,
]:
    """Collect bounded source, loaded-module, process, and boot observations."""

    try:
        process = _capture_process_identity()
    except Exception:
        process = None
    process_data = process.to_dict() if process is not None else None
    boot_manifest = None
    boot_digest = None
    source_data = None
    loaded_data = None
    try:
        identity_paths = _resolve_worker_identity_paths(
            source_root=settings.WORKER_SOURCE_ROOT,
            runtime_root=settings.RUNTIME_ROOT,
        )
        boot_manifest, boot_digest = _matching_worker_boot_manifest(
            identity_paths.identity_dir, process
        )
        candidate = _build_candidate_source_manifest(
            identity_paths.source_root,
            affected_modules=_DEFAULT_AFFECTED_MODULES,
        )
        source_data = candidate.to_dict()
        loaded_data = [
            dict(item) for item in _capture_loaded_module_provenance(candidate)
        ]
    except Exception:
        # Provenance is optional diagnostic evidence. Its absence is recorded
        # by the projection as INCONCLUSIVE and never changes task semantics.
        pass
    return boot_manifest, boot_digest, process_data, source_data, loaded_data


def _start_task_invocation_provenance(
    *,
    celery_task: Any,
    project_id: int | None,
    session_id: int,
    task_id: int,
    task_execution_id: int | None,
    project_dir: Any,
    invocation_started_at: datetime,
) -> tuple[dict[str, Any], Any]:
    try:
        request = getattr(celery_task, "request", None)
        delivery_info = getattr(request, "delivery_info", None)
        (
            worker_boot_manifest,
            worker_boot_manifest_digest,
            worker_process_identity,
            current_source_manifest,
            current_loaded_modules,
        ) = _invocation_worker_evidence()
        projection = _build_invocation_projection(
            project_id=project_id,
            task_id=task_id,
            session_id=session_id,
            task_execution_id=task_execution_id,
            celery_request_id=getattr(request, "id", None),
            celery_retry_count=getattr(request, "retries", None),
            delivery_redelivered=(
                delivery_info.get("redelivered")
                if isinstance(delivery_info, dict)
                else None
            ),
            invocation_started_at=invocation_started_at,
            worker_boot_manifest=worker_boot_manifest,
            worker_boot_manifest_digest=worker_boot_manifest_digest,
            worker_process=worker_process_identity,
            current_source_manifest=current_source_manifest,
            current_loaded_modules=current_loaded_modules,
        )
    except Exception:
        # Optional provenance cannot alter task/evaluator/publication results.
        return {}, _bind_invocation_reference(
            _InvocationProvenanceReference(
                invocation_attempt_id=uuid.uuid4().hex,
                projection_journal_reference=None,
                worker_boot_manifest_id=None,
                worker_boot_manifest_digest=None,
                attempt_number=None,
                classification=_INVOCATION_INCONCLUSIVE,
            )
        )
    if project_dir is not None and project_id is not None:
        reference = _persist_invocation_projection(
            project_dir=project_dir,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            projection=projection,
        )
    else:
        reference = _reference_from_projection(
            projection,
            journal_reference=None,
            attempt_number=None,
            classification=_INVOCATION_INCONCLUSIVE,
        )
    return projection, _bind_invocation_reference(reference)


from app.services.agents.agent_runtime import (
    BackendRole,
    resolve_backend_name_for_role,
    resolve_runtime_configuration,
    validate_runtime_provider_contract,  # noqa: F401 - retained Worker seam symbol
)
from app.services.agents.subprocess_lifecycle import (
    register_forced_termination_cleanup,
)
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.session.execution_policy import (
    classify_failure,
    resolve_failure_phase,
)
from app.services.session.session_execution_service import (
    update_execution_failure_metadata,
)
from app.services.orchestration import (
    EXECUTION_PROFILE_SOURCE_REVIEW_HEURISTIC as _EXECUTION_PROFILE_SOURCE_REVIEW_HEURISTIC,
    EXECUTION_PROFILE_SOURCE_TASK_ROW as _EXECUTION_PROFILE_SOURCE_TASK_ROW,
    STALE_RUN_GUARD_SECONDS,
    OrchestrationRunContext,
    TaskWorkspaceViolationError,
    ValidatorService,
    build_task_report_payload as _build_task_report_payload,
    extract_plan_steps as _extract_plan_steps,
    extract_structured_text as _extract_structured_text,
    looks_like_truncated_multistep_plan as _looks_like_truncated_multistep_plan,
    normalize_plan_with_live_logging as _normalize_plan_with_live_logging,
    normalize_step as _normalize_step,
    render_task_report as _render_task_report,
    run_virtual_merge_gate as _run_virtual_merge_gate,
    should_execute_in_canonical_project_root as _should_execute_in_canonical_project_root,
    should_force_review_execution_profile as _should_force_review_execution_profile,
)
from app.services.orchestration.lifecycle.worker_bootstrap import (
    build_claimed_details as _build_claimed_details,
    run_start_runtime_identity as _run_start_runtime_identity,
    should_use_configured_planning_runtime,
)
from app.services.orchestration.worker_identity import (
    DEFAULT_AFFECTED_MODULES as _DEFAULT_AFFECTED_MODULES,
    WorkerBootIdentityManifest as _WorkerBootIdentityManifest,
    build_candidate_source_manifest as _build_candidate_source_manifest,
    capture_loaded_module_provenance as _capture_loaded_module_provenance,
    capture_process_identity as _capture_process_identity,
    collect_worker_configuration as _collect_worker_configuration,
    create_worker_boot_identity as _create_worker_boot_identity,
    load_candidate_identity_pin as _load_candidate_identity_pin,
    preload_affected_modules_for_worker as _preload_affected_modules_for_worker,
    preload_evaluator_module_for_worker as _preload_evaluator_module_for_worker,
    resolve_worker_identity_paths as _resolve_worker_identity_paths,
)
from app.services.execution.one_shot_dispatch import (
    WorkerIdentityAttestation as _OneShotWorkerIdentityAttestation,
)
from app.services.execution.one_shot_routing import (
    OneShotDelivery as _OneShotDelivery,
    is_one_shot_delivery as _is_one_shot_delivery,
    requested_authorization_uuid as _requested_one_shot_authorization_uuid,
    route_one_shot_delivery as _route_one_shot_delivery,
)
from app.services.execution.one_shot_supervisor_client import (
    configured_supervisor as _configured_one_shot_supervisor,
)
from app.services.orchestration.invocation_provenance import (
    INCONCLUSIVE as _INVOCATION_INCONCLUSIVE,
    InvocationProvenanceReference as _InvocationProvenanceReference,
    bind_invocation_reference as _bind_invocation_reference,
    build_invocation_projection as _build_invocation_projection,
    persist_invocation_projection as _persist_invocation_projection,
    reference_from_projection as _reference_from_projection,
    reset_invocation_reference as _reset_invocation_reference,
)
from app.services.orchestration.execution.executor_workspace_binding import (
    SUPPORTED_LOCAL_MODEL_REF as _SUPPORTED_LOCAL_MODEL_REF,
)
from app.services.orchestration.lifecycle.worker_capacity import (
    BACKEND_CAPACITY_RETRY_MAX_RETRIES,
    backend_capacity_retry_state,
    prepare_backend_capacity_retry,
)
from app.services.orchestration.coordinators.completion_coordinator import (
    CompletionCoordinator as _CompletionCoordinator,
)
from app.services.orchestration.coordinators.failure_coordinator import (
    FailureCoordinator as _FailureCoordinator,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import (
    append_orchestration_event as _append_orchestration_event,
    record_live_log as _record_live_log,
    record_validation_verdict as _record_validation_verdict,
    save_orchestration_checkpoint as _save_orchestration_checkpoint,
)
from app.tasks.worker_support.workspace import (
    build_dispatch_workspace_restore as _build_dispatch_workspace_restore,
)
from app.services.orchestration.execution.runtime import (
    build_runtime_executor_context as _build_runtime_executor_context,
    dispose_runtime_workspace_safely as _dispose_runtime_workspace_safely,
    get_state_manager_read_path as _get_state_manager_read_path,
    maybe_allocate_runtime_workspace as _maybe_allocate_runtime_workspace,
    maybe_bind_runtime_cwd_override as _maybe_bind_runtime_cwd_override,
    reused_workspace_baseline_source as _reused_workspace_baseline_source,
    resolve_workspace_contract_args as _resolve_workspace_contract_args,
    snapshot_workspace_before_run as _snapshot_workspace_before_run,
    workspace_snapshot_key as _workspace_snapshot_key,
    write_project_state_snapshot as _write_project_state_snapshot,
)
from app.services.orchestration.execution.runtime_context import (
    RuntimeExecutorContext,
)
from app.services.orchestration.phases.execution_loop import (
    execute_step_loop as _execute_step_loop,
)
from app.services.orchestration.phases.planning_flow import (
    execute_planning_phase as _execute_planning_phase,
    refuse_without_generated_code_execution as _refuse_without_generated_code_execution,
)
from app.services.orchestration.error_handler import error_handler
from app.services.workspace.checkpoint_service import CheckpointService
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.services.workspace.task_sandbox_allocator import (
    RUNTIME_SCHEMA_VERSION as _RUNTIME_SCHEMA_VERSION,
    TaskSandbox,
)
from app.services.workspace.system_settings import get_effective_runtime_root
from app.services.tasks.service import TaskService
from app.services.orchestration.prompt_templates import (
    OrchestrationStatus,
    OrchestrationState,
)
from app.services.session.session_runtime_service import (
    queue_task_for_session as _queue_task_for_session,
)
from app.services.tasks.execution import (
    create_task_execution,
    get_task_execution,
)
from app.services.human_guidance.service import resolve_guidance_runtime_target
from app.services.orchestration.policy import get_policy_profile
from app.services.orchestration.policy import (
    COMPLETION_REPAIR_TIMEOUT_SECONDS,
    COMPLETION_VERIFICATION_TIMEOUT_SECONDS,
    DEBUG_TIMEOUT_SECONDS,
    ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS,
    ORCHESTRATION_TASK_TIME_LIMIT_SECONDS,
    PLANNING_REPAIR_TIMEOUT_SECONDS,
    SUMMARY_TIMEOUT_SECONDS,
)
from app.task_intent import normalize_task_intent
from app.services.orchestration.state.execution_states import TerminalReason
from app.services.orchestration.run_state.transitions import TaskCompletionRejected
from app.services.workspace.system_settings import get_effective_policy_profile
from app.services.orchestration.validation.workspace_guard import (
    verify_workspace_contract,
)
from app.services.session.session_execution_service import (
    mark_execution_cancelled,
    mark_execution_failed,
    mark_execution_running,
)
from app.services.orchestration.state.session_state import (
    mark_session_failed,
    mark_session_paused,
    mark_session_running,
)
from app.services.orchestration.lifecycle.transitions import (
    LifecycleTransitionError,
    begin_atomic_claim_transaction,
    continuation_transport_retry_count_matches,
    finalize_logical_failure,
    revoke_autonomous_continuation,
    schedule_continuation,
)
from app.services.orchestration.lifecycle.terminal_handoff import (
    terminal_attempt_handoff_from_planning_result,
)
from app.services.workspace.project_mutation_lock import project_mutation_lock
from app.services.observability import (
    build_text_trace_payload,
    flush_langfuse,
    langfuse_tracing_enabled,
    start_langfuse_observation,
    update_langfuse_observation,
)
from app.services.observability.runtime_identity import (
    build_runtime_identity_projection,
)

logger = logging.getLogger(__name__)


def _capacity_admission_backend(backend_name: str):
    """Return a registered capacity descriptor, or skip it for gated test stubs."""

    if settings.ENABLE_TEST_RUNTIME_BACKENDS and backend_name in {
        "stub_success",
        "stub_capacity",
    }:
        return None
    return get_backend_descriptor(backend_name)


def _release_backend_slot_safely(
    redis_client: Any,
    backend_id: str,
    *,
    session_id: int,
    task_execution_id: Optional[int],
    expected_owner_evidence: Optional[str] = None,
) -> Optional[bool]:
    """Release this dispatch's slot only while its owner evidence still matches."""
    from app.services.agents.backend_concurrency import (
        release_backend_slot_if_owner,
    )

    try:
        released = release_backend_slot_if_owner(
            redis_client,
            backend_id,
            session_id,
            expected_owner_evidence,
        )
    except Exception as exc:
        logger.warning(
            "[ORCHESTRATION] Backend slot release raised for backend=%s "
            "session_id=%s task_execution_id=%s: %s",
            backend_id,
            session_id,
            task_execution_id,
            exc,
        )
        return None
    if released is False:
        logger.warning(
            "[ORCHESTRATION] Backend slot release failed or was ownership-fenced "
            "for backend=%s session_id=%s task_execution_id=%s",
            backend_id,
            session_id,
            task_execution_id,
        )
    return released


MAX_SUBFOLDER_COLLISION_ATTEMPTS = 999


from celery.signals import worker_init, worker_ready

from app.tasks.worker_support.worker_helpers import (
    _apply_checkpoint_payload,
    _restart_plan_in_fresh_workspace,
    _build_base_project_context,
    _claim_continuation_for_worker,
    _claim_queued_task_for_worker,
    _coerce_utc_datetime,
    _decode_context_snapshot_object,
    _emit_dispatch_rejected,
    _find_queued_event_for_dispatch,
    _get_latest_session_task_link,
    _get_next_pending_project_task,
    _inject_progress_notes_into_context,
    _parse_event_timestamp,
    _runtime_selection_details,
    _should_reject_stale_dispatch_claim,
    _sync_task_execution_from_task_state,
    _sync_task_execution_state,
)


@worker_init.connect
def preload_worker_evaluator_provenance(sender=None, **kwargs):
    """Load and attest the evaluator before Celery starts the worker pool."""
    del sender, kwargs
    try:
        record = _preload_evaluator_module_for_worker(
            settings.WORKER_SOURCE_ROOT,
            established_before_task_execution=True,
        )
        logger.info(
            "Worker evaluator provenance: status=%s pid=%s source_sha256=%s",
            record.get("evaluator_identity_status"),
            record.get("worker_pid"),
            record.get("source_sha256"),
        )
    except Exception as exc:  # noqa: BLE001 - provenance must not block worker boot
        logger.error(
            "Worker evaluator provenance inconclusive; worker startup continues: %s",
            type(exc).__name__,
        )
    preloaded = _preload_affected_modules_for_worker()
    logger.info(
        "Worker affected-module preload: preloaded=%d failed=%s",
        len(preloaded["preloaded"]),
        preloaded["failed"],
    )


def worker_configuration_fingerprint(worker_app, worker_runtime):
    """Return the Worker configuration identity recorded at boot.

    ``worker_runtime`` is the WorkController carrying effective concurrency.
    Offline pin authoring calls this with an explicit expected runtime.
    """
    return _collect_worker_configuration(
        settings,
        getattr(worker_app, "conf", {}),
        worker_runtime=worker_runtime,
        operational_values={
            "task.soft_time_limit_seconds": ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS,
            "task.time_limit_seconds": ORCHESTRATION_TASK_TIME_LIMIT_SECONDS,
            "retry.max_retries": {
                "execute_orchestration_task": BACKEND_CAPACITY_RETRY_MAX_RETRIES,
                "scheduled_task_execution": 1,
            },
            "retry.countdown_seconds": {
                "capacity": 15,
                "scheduled_task_execution": 5,
            },
            "retry.redelivery_policy": {
                "acks_late": True,
                "reject_on_worker_lost": True,
                "acks_on_failure_or_timeout": True,
            },
            "task.decorator_time_limits": {
                "execute_orchestration_task": {
                    "soft": ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS,
                    "hard": ORCHESTRATION_TASK_TIME_LIMIT_SECONDS,
                }
            },
            "policy.timeout_policy": {
                "planning_synthesis": getattr(
                    settings, "PLANNING_SYNTHESIS_TIMEOUT_SECONDS", None
                ),
                "replan_synthesis": getattr(
                    settings, "REPLAN_SYNTHESIS_TIMEOUT_SECONDS", None
                ),
                "planning_repair": PLANNING_REPAIR_TIMEOUT_SECONDS,
                "debug": DEBUG_TIMEOUT_SECONDS,
                "summary": SUMMARY_TIMEOUT_SECONDS,
                "completion_verification": COMPLETION_VERIFICATION_TIMEOUT_SECONDS,
                "completion_repair": COMPLETION_REPAIR_TIMEOUT_SECONDS,
            },
            "d37.binding.route_behavior": {
                "binding": "ephemeral-runtime",
                "selected_model": _SUPPORTED_LOCAL_MODEL_REF,
                "fallbacks": [],
            },
        },
        task_registry=getattr(worker_app, "tasks", None),
    )


@worker_ready.connect
def on_worker_ready(sender, **kwargs):
    """On cold boot, immediately recover sessions orphaned by a previous worker crash.

    The periodic beat sweep fires every 15 min; this closes the cold-start gap.
    stale_after_seconds=60 gives a brief grace window for rolling restarts.
    """
    try:
        worker_app = getattr(sender, "app", celery_app)
        configuration_fingerprint = worker_configuration_fingerprint(
            worker_app,
            # worker_ready's sender is the Consumer; the effective concurrency
            # lives on its WorkController.
            getattr(sender, "controller", None),
        )
        identity_paths = _resolve_worker_identity_paths(
            source_root=settings.WORKER_SOURCE_ROOT,
            runtime_root=settings.RUNTIME_ROOT,
        )
        # The pin comes only from operator-controlled startup configuration,
        # read once in the Worker master; task payloads cannot supply it.
        candidate_pin_load = _load_candidate_identity_pin(
            getattr(settings, "WORKER_CANDIDATE_PIN_PATH", ""),
            source_root=identity_paths.source_root,
            runtime_root=(
                settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT or settings.RUNTIME_ROOT
            ),
            require_outside_runtime=settings.CONTROLLED_WORKER_IDENTITY_REQUIRED,
        )
        manifest_path, boot_manifest = _create_worker_boot_identity(
            source_root=identity_paths.source_root,
            identity_dir=identity_paths.identity_dir,
            sender=sender,
            configuration_fingerprint=configuration_fingerprint,
            candidate_pin_load=candidate_pin_load,
        )
        logger.info(
            "Worker boot identity manifest created: record_id=%s status=%s "
            "pin_status=%s path=%s",
            boot_manifest.record_id,
            boot_manifest.identity_status,
            boot_manifest.candidate_pin_status,
            manifest_path,
        )
    except (
        Exception
    ) as exc:  # noqa: BLE001 - readiness must not loop on evidence failure
        logger.error(
            "Worker boot identity manifest unavailable; Worker is not identity-verified: %s",
            exc,
        )
    try:
        db = get_db_session()
        try:
            from app.services.session.recovery_coordinator import (
                inspect_startup_running_executions,
            )

            observed = inspect_startup_running_executions(
                db,
                stale_after_seconds=60,
            )
            requested = [item for item in observed if item.get("recovery_eligible")]
            if requested:
                logger.warning(
                    "Worker boot recovery: deferred %d stale execution(s) to periodic "
                    "orphan maintenance: %s",
                    len(requested),
                    [r.get("execution_id") for r in requested],
                )
            else:
                logger.info("Worker boot reconciliation: no stale executions found.")

            # Phase 22B-1X1: a force-terminated worker cannot run its slot
            # release, so boot is the first canonical boundary where its
            # abandoned backend slots can be proven stale and reclaimed.
            reconcile_backend_slots_on_boot(db)
        finally:
            db.close()
    except Exception as exc:
        logger.error("Worker boot recovery scan failed: %s", exc)
    report_openclaw_binding_residue_on_boot()


def report_openclaw_binding_residue_on_boot() -> Optional[Dict[str, Any]]:
    """Phase 37 Pre-B-F2B: surface crash residue at boot. Report-only.

    A SIGKILLed worker cannot release its bindings; boot is the first point
    where the residue is observable. Removal stays an explicit operator
    action (scripts/maintenance/openclaw_binding_reconcile.py --apply).
    """

    try:
        from app.services.orchestration.execution.binding_reconciliation import (
            reconcile_binding_artifacts,
        )

        summary = reconcile_binding_artifacts(apply=False).get("summary")
    except Exception as exc:  # noqa: BLE001 - boot must not fail on residue scan
        logger.warning("Worker boot OpenClaw binding residue scan failed: %s", exc)
        return None
    if summary and summary.get("total"):
        logger.warning(
            "Worker boot OpenClaw binding residue (report-only): %s", summary
        )
    return summary


def reconcile_backend_slots_on_boot(db) -> Optional[Dict[str, Any]]:
    """Reclaim backend slots abandoned by a previous worker process."""

    try:
        from app.services.agents.backend_concurrency import make_redis_client
        from app.services.agents.backend_slot_reconciliation import (
            reconcile_all_backend_slots,
        )

        result = reconcile_all_backend_slots(db, make_redis_client())
    except Exception as exc:  # noqa: BLE001 - boot must not fail on Redis
        logger.warning("Worker boot backend-slot reconciliation failed: %s", exc)
        return None
    if result["released_stale"] or result["ambiguous"]:
        logger.warning(
            "Worker boot backend-slot reconciliation: released=%d ambiguous=%d of %d",
            result["released_stale"],
            result["ambiguous"],
            result["evaluated"],
        )
    else:
        logger.info(
            "Worker boot backend-slot reconciliation: no stale slots (%d evaluated)",
            result["evaluated"],
        )
    return result


def _one_shot_worker_identity_attestation(
    expected_binding: Optional[Dict[str, Any]] = None,
) -> Optional[Any]:
    """This process's own boot identity record, or None when unavailable.

    The recorded classification is used as-is; nothing here upgrades an
    INCONCLUSIVE or pin-less record.
    """

    try:
        if settings.CONTROLLED_WORKER_IDENTITY_REQUIRED:
            if not isinstance(expected_binding, dict):
                return None
            evidence = verify_controlled_worker_identity(
                source_root=settings.WORKER_SOURCE_ROOT,
                runtime_root=settings.RUNTIME_ROOT,
                pin_path=settings.WORKER_CANDIDATE_PIN_PATH,
                pin_protected_root=(
                    settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT
                    or settings.RUNTIME_ROOT
                ),
                expected_node_identity=settings.CONTROLLED_WORKER_NODE_IDENTITY,
                expected_pid=os.getpid(),
                expected_binding=expected_binding,
            )
            if not evidence.identity_verified or evidence.manifest is None:
                return None
            return _OneShotWorkerIdentityAttestation.from_boot_manifest(
                evidence.manifest
            )
        identity_paths = _resolve_worker_identity_paths(
            source_root=settings.WORKER_SOURCE_ROOT,
            runtime_root=settings.RUNTIME_ROOT,
        )
        manifest, _ = _matching_worker_boot_manifest(
            identity_paths.identity_dir, _capture_process_identity()
        )
        if manifest is None:
            return None
        return _OneShotWorkerIdentityAttestation.from_boot_manifest(
            _WorkerBootIdentityManifest.from_dict(manifest)
        )
    except Exception:
        return None


def _one_shot_supervisor() -> Any:
    # Unconfigured: UnavailableSupervisor. Partial or invalid: refuses.
    return _configured_one_shot_supervisor(
        settings.ONE_SHOT_SUPERVISOR_SOCKET, settings.ONE_SHOT_SUPERVISOR_UID
    )


def _route_one_shot_if_requested(
    task_request: Any,
    *,
    session_id: int,
    task_id: int,
    task_execution_id: Optional[int],
    expected_session_instance_id: Optional[str],
    context: Optional[Dict[str, Any]],
    continuation_present: bool,
) -> Optional[Dict[str, Any]]:
    """Return a terminal result for a one-shot delivery, else None.

    Runs before the legacy lifecycle opens its session, lock, or cleanup, so
    a one-shot delivery never reaches legacy execution, retry, or recovery.
    """

    db = get_db_session()
    try:
        if not _is_one_shot_delivery(db, task_id, context):
            return None
        delivery_info = getattr(task_request, "delivery_info", None) or {}
        result = _route_one_shot_delivery(
            db,
            _OneShotDelivery(
                session_id=session_id,
                task_id=task_id,
                task_execution_id=task_execution_id,
                expected_session_instance_id=expected_session_instance_id,
                authorization_uuid=_requested_one_shot_authorization_uuid(context),
                continuation_present=continuation_present,
                redelivered=bool(
                    delivery_info.get("redelivered")
                    or getattr(task_request, "retries", 0)
                ),
            ),
            worker_identity=lambda: _one_shot_worker_identity_attestation(
                (context or {}).get(CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY)
                if settings.CONTROLLED_WORKER_IDENTITY_REQUIRED
                else None
            ),
            supervisor=_one_shot_supervisor(),
        )
        return result.as_task_result()
    finally:
        db.close()


class AcceptanceAuthorityRefusal(ValueError):
    """An execution cannot prove which persisted text has acceptance authority."""


def _refresh_worker_admission_state(
    db,
    *,
    task_id: int,
    session_id: int,
    task_execution_id: Optional[int],
) -> tuple[Optional[Task], Optional[SessionModel], Optional[TaskExecution]]:
    """Reload admission rows after the canonical project lock is acquired."""

    db.expire_all()
    task = db.query(Task).populate_existing().filter(Task.id == task_id).first()
    session = (
        db.query(SessionModel)
        .populate_existing()
        .filter(SessionModel.id == session_id)
        .first()
    )
    task_execution = (
        db.query(TaskExecution)
        .populate_existing()
        .filter(TaskExecution.id == task_execution_id)
        .first()
        if task_execution_id is not None
        else None
    )
    return task, session, task_execution


def _resolve_worker_acceptance_authority(
    db,
    *,
    task: Optional[Task],
    session: Optional[SessionModel],
    task_execution: Optional[TaskExecution],
    task_execution_id: Optional[int],
    session_id: int,
    task_id: int,
    prompt: str,
    expected_session_instance_id: Optional[str],
    celery_task_id: Optional[str],
    continuation_claimed: bool,
    continuation_kind: Optional[str],
) -> tuple[Optional[str], str, str]:
    """Verify persisted attempt provenance and return acceptance/repair sources."""

    def _refuse(reason: str):
        raise AcceptanceAuthorityRefusal(f"acceptance_provenance_refused:{reason}")

    if (
        task is None
        or session is None
        or task_execution is None
        or task_execution_id is None
        or task_execution.id != task_execution_id
        or task_execution.task_id != task_id
        or task_execution.session_id != session_id
        or task.id != task_id
        or session.id != session_id
        or task_execution.status != TaskStatus.RUNNING
    ):
        _refuse("task_execution_binding_mismatch")

    invocation = task_execution.dispatch_invocation
    managed = task_execution.dispatch_state is not None
    if managed:
        if (
            task_execution.dispatch_state != "CLAIMED"
            or task_execution.dispatch_kind not in {"ROOT", "RETRY", "RECOVERY"}
            or not isinstance(invocation, dict)
            or not expected_session_instance_id
            or task_execution.dispatch_session_instance_id
            != expected_session_instance_id
            or session.instance_id != expected_session_instance_id
            or not celery_task_id
            or task_execution.dispatch_celery_task_id != celery_task_id
        ):
            _refuse("managed_dispatch_identity_mismatch")
        if (
            dispatch_value_sha256(invocation)
            != task_execution.dispatch_invocation_sha256
        ):
            _refuse("invocation_digest_mismatch")
        if (
            type(invocation.get("version")) is not int
            or invocation.get("version") != 1
            or invocation.get("session_id") != session_id
            or invocation.get("task_id") != task_id
        ):
            _refuse("invocation_execution_binding_mismatch")
        prompt_source = invocation.get("prompt_source")
        persisted_prompt = (
            (task.description or "").strip()
            if prompt_source == "description"
            else (task.title or "").strip() if prompt_source == "title" else None
        )
        if persisted_prompt is None:
            _refuse("invocation_prompt_source_invalid")
        if (
            hashlib.sha256(persisted_prompt.encode("utf-8")).hexdigest()
            != invocation.get("prompt_sha256")
            or prompt != persisted_prompt
        ):
            _refuse("broker_prompt_differs_from_persisted_reference")
    elif (
        invocation is not None or task_execution.dispatch_invocation_sha256 is not None
    ):
        _refuse("partial_managed_invocation")

    recovery_identity = task_execution.dispatch_kind == "RECOVERY" or (
        continuation_claimed and continuation_kind == "automatic_recovery"
    )
    if recovery_identity and has_active_operator_request_changes_review(
        task, db=db, task_execution=task_execution
    ):
        _refuse("request_changes_review_active")

    authority_present = managed and "acceptance_authority" in invocation
    if not authority_present:
        if recovery_identity:
            return None, "verified_recovery_legacy", prompt
        if task.workspace_status == "changes_requested":
            _refuse("request_changes_metadata_missing")
        if managed:
            return None, "verified_legacy_ordinary", prompt
        return None, "unverified_legacy", prompt

    authority = invocation.get("acceptance_authority")
    if not valid_acceptance_authority(authority):
        _refuse("authority_metadata_invalid")
    if authority["task_description_sha256"] != dispatch_value_sha256(task.description):
        _refuse("task_description_changed")

    if recovery_identity:
        _refuse("authority_mode_conflicts_with_recovery")
    if authority["acceptance_mode"] == "ordinary":
        if task.workspace_status == "changes_requested":
            _refuse("ordinary_mode_conflicts_with_active_review")
        return None, "verified_ordinary", prompt

    if authority["acceptance_mode"] != "request_changes":
        _refuse("authority_mode_unsupported")
    if (
        authority["trusted_source_kind"] != "operator_task_description"
        or not isinstance(task.description, str)
        or not task.description.strip()
        or task.workspace_status not in {"changes_requested", "isolated", "in_progress"}
        or not isinstance(task.promotion_note, str)
        or not task.promotion_note.strip()
        or authority["promotion_note_sha256"]
        != dispatch_value_sha256(task.promotion_note)
    ):
        _refuse("request_changes_source_changed")

    from app.services.tasks.service import TaskService

    task_service = TaskService(db)
    try:
        repair_change_set = task_service.verify_request_changes_issuance_witness(
            task=task,
            task_execution=task_execution,
        )
    except ValueError as exc:
        _refuse(str(exc))

    repair_prompt = task_service.build_request_changes_repair_prompt(
        task=task,
        base_prompt=task.description,
        change_set=repair_change_set,
    )
    return task.description, "verified_request_changes", repair_prompt


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=60,
    time_limit=ORCHESTRATION_TASK_TIME_LIMIT_SECONDS,
    soft_time_limit=ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS,
    acks_late=True,
    reject_on_worker_lost=True,
    acks_on_failure_or_timeout=True,
    queue=settings.CELERY_QUEUE_NAME,
)
def execute_orchestration_task(
    self,
    session_id: int,
    task_id: int,
    prompt: str,
    timeout_seconds: int = 300,
    context: Optional[Dict[str, Any]] = None,
    resume_checkpoint_name: Optional[str] = None,
    expected_session_instance_id: Optional[str] = None,
    task_execution_id: Optional[int] = None,
    queued_event_id: Optional[str] = None,
    continuation_task_id: Optional[int] = None,
    continuation_kind: Optional[str] = None,
    continuation_retry_count: Optional[int] = None,
    planning_backend_override: Optional[str] = None,
    planning_escalation_metadata: Optional[Dict[str, Any]] = None,
):
    """
    Execute an orchestration task with multi-step runtime coordination

    Workflow:
    1. PLANNING → Generate step plan
    2. EXECUTING → Execute each step
    3. DEBUGGING → Fix failed steps
    4. DONE → Summarize completion

    Args:
        session_id: Session ID
        task_id: Task ID
        prompt: Task prompt to execute
        timeout_seconds: Maximum execution time
        context: Additional context
    """
    one_shot_result = _route_one_shot_if_requested(
        self.request,
        session_id=session_id,
        task_id=task_id,
        task_execution_id=task_execution_id,
        expected_session_instance_id=expected_session_instance_id,
        context=context,
        continuation_present=any(
            value is not None
            for value in (
                continuation_task_id,
                continuation_kind,
                continuation_retry_count,
            )
        ),
    )
    if one_shot_result is not None:
        return one_shot_result
    invocation_started_at = datetime.now(timezone.utc)
    invocation_reference_token = None
    db = get_db_session()
    session: Optional[SessionModel] = None
    task: Optional[Task] = None
    project: Optional[Project] = None
    orchestration_state: Optional[OrchestrationState] = None
    session_task_link: Optional[SessionTask] = None
    trace_context_manager = None
    trace_observation = None
    run_ctx: Optional[OrchestrationRunContext] = None
    execution_profile: str = "full_lifecycle"
    validation_profile: str = "implementation"
    runs_in_canonical_baseline: bool = False
    active_policy = None
    restore_workspace_snapshot_if_needed = None
    project_mutation_lock_context = None
    _backend_slot_acquired: bool = False
    _backend_slot_backend_id: Optional[str] = None
    _backend_slot_redis = None
    _backend_slot_owner_evidence: Optional[str] = None
    _backend_slot_acquisition_attempted = False
    _resolved_execution_backend: str = settings.AGENT_BACKEND
    planning_runtime_service = None
    active_failure_phase: Optional[str] = None
    task_execution: Optional[TaskExecution] = None
    identity_projection = None
    runtime_selection: Dict[str, Any] = {}
    # Phase 23C: set only when RUNTIME_WORKSPACE_ENABLED redirects execution
    # into an allocated Task Execution Sandbox. `finally` disposes it
    # unconditionally (success, failure, cancellation, timeout, exception)
    # whenever it is not None.
    _runtime_sandbox: Optional[TaskSandbox] = None
    _runtime_sandbox_project_root: Optional[Path] = None
    # Phase 23D: the single Runtime Executor Context for this dispatch, built
    # alongside _runtime_sandbox above. Phase 23D-2: every canonical-baseline
    # dispatch (fresh, retry, auto-advance, checkpoint/recovery resume) builds
    # one; only non-canonical task-subfolder dispatch leaves it None.
    _runtime_context: Optional[RuntimeExecutorContext] = None
    runtime_service = None
    acceptance_task_prompt: Optional[str] = None
    acceptance_authority_status: Optional[str] = None
    is_e3_continuation_dispatch = any(
        value is not None
        for value in (
            continuation_task_id,
            continuation_kind,
            continuation_retry_count,
        )
    )
    continuation_claimed = False
    capacity_retry_scheduled = False
    capacity_claim_result = None
    capacity_acquisition_uncertain = False
    completion_rejected = False

    # Phase 23D-3: if this worker process is force-terminated (SIGTERM, e.g.
    # via the intervention/pause path's `revoke_session_celery_tasks
    # (terminate=True)`), this closure -- reading the enclosing function's
    # locals at signal-delivery time, not at registration time -- releases
    # the ephemeral OpenClaw config binding and disposes the Task Execution
    # Sandbox exactly as the normal-path `finally` below does, but from
    # inside the SIGTERM handler itself, after the OpenClaw CLI child's
    # process group has already been killed. `_unregister_forced_termination_
    # cleanup` is called first thing in the normal `finally` so this never
    # double-runs against a dispatch that already completed on its own.
    def _forced_termination_cleanup() -> None:
        if (
            _backend_slot_acquired
            and _backend_slot_redis is not None
            and _backend_slot_backend_id
        ):
            _release_backend_slot_safely(
                _backend_slot_redis,
                _backend_slot_backend_id,
                session_id=session_id,
                task_execution_id=task_execution_id,
                expected_owner_evidence=_backend_slot_owner_evidence,
            )
        for _bound_runtime_service in (runtime_service, planning_runtime_service):
            if _bound_runtime_service is not None and hasattr(
                _bound_runtime_service, "release_runtime_workspace_binding"
            ):
                _bound_runtime_service.release_runtime_workspace_binding()
        if _runtime_sandbox is not None:
            _dispose_runtime_workspace_safely(
                _runtime_sandbox,
                project_root=_runtime_sandbox_project_root,
                logger_obj=logger,
            )

    _unregister_forced_termination_cleanup = register_forced_termination_cleanup(
        _forced_termination_cleanup
    )

    try:
        # Get session and task
        session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
        task = db.query(Task).filter(Task.id == task_id).first()

        if not session or not task:
            raise ValueError("Session or task not found")

        if os.environ.get("ORCHESTRATOR_PROVIDER_FREE_MODE", "").strip() == "1":
            if not provider_free_stored_plan_context_matches(context, task.steps):
                raise WorkerBoundaryViolation(
                    "provider-free canonical execution requires a bound stored Plan"
                )

        # E3 is opt-in at the dispatch boundary. Legacy dispatches remain
        # compatible, while any delivery carrying continuation metadata must
        # take the strict identity fence and may not create a replacement
        # TaskExecution when its exact identity is absent.
        intent_mode = normalize_task_intent(getattr(task, "intent_mode", None))

        planner_contract = None
        if isinstance(context, dict) and isinstance(
            context.get("planner_contract"), dict
        ):
            planner_contract = dict(context["planner_contract"])

        execution_configuration = resolve_runtime_configuration(
            db,
            BackendRole.EXECUTION,
        )
        planning_configuration = resolve_runtime_configuration(
            db,
            BackendRole.PLANNING,
        )
        # Resolving role configurations is not provider admission. A trusted
        # stored Plan can complete through structured Orchestrator/Sandbox
        # operations without inference. The role runtime validates its full
        # provider contract immediately before execute_task/invoke_prompt, so
        # any planning, execution, repair, or recovery inference still fails
        # closed before the provider call.
        _resolved_execution_backend = execution_configuration.backend_name
        resolved_planning_backend = planning_configuration.backend_name

        if task_execution_id is None and not is_e3_continuation_dispatch:
            # Missing TE identity is a legacy transport shape. It may keep
            # working while enforcement is disabled, but enforcement never
            # reconstructs lineage from Session/Task matching.
            if getattr(task, "workspace_status", None) == "changes_requested" or bool(
                getattr(task, "promotion_note", None)
            ):
                raise AcceptanceAuthorityRefusal(
                    "acceptance_provenance_refused:task_execution_identity_missing"
                )
            require_dispatch_identity(
                db,
                task_execution=None,
                session_instance_id=expected_session_instance_id,
            )
            task_execution = create_task_execution(
                db,
                session_id=session_id,
                task_id=task_id,
            )
            task_execution_id = task_execution.id
        else:
            task_execution = get_task_execution(db, task_execution_id)

        identity_projection = build_runtime_identity_projection(
            db,
            task_execution=task_execution,
            task_execution_id=task_execution_id,
            planning_configuration=planning_configuration,
            execution_configuration=execution_configuration,
        )
        runtime_selection = _runtime_selection_details(
            db,
            task_execution=task_execution,
            task_execution_id=task_execution_id,
            planning_configuration=planning_configuration,
            execution_configuration=execution_configuration,
            identity_projection=identity_projection,
        )

        # Establish correlation before the first per-invocation log/event.
        # The identity-aware control-state root is the same for the canonical
        # project root and task-subfolder legacy paths used later in dispatch.
        project = (
            db.query(Project).filter(Project.id == session.project_id).first()
            if session.project_id
            else None
        )
        invocation_project_dir = None
        if project is not None and project.workspace_path:
            invocation_project_dir = project_control_state_location(
                Path(
                    resolve_project_workspace_path(project.workspace_path, project.name)
                ),
                project.id,
                db=db,
            )
        _invocation_projection, invocation_reference_token = (
            _start_task_invocation_provenance(
                celery_task=self,
                project_id=project.id if project else None,
                session_id=session_id,
                task_id=task_id,
                task_execution_id=task_execution_id,
                project_dir=invocation_project_dir,
                invocation_started_at=invocation_started_at,
            )
        )

        def emit_live(
            level: str, message: str, metadata: Optional[Dict[str, Any]] = None
        ) -> None:
            metadata_with_execution = dict(metadata or {})
            metadata_with_execution.setdefault("task_execution_id", task_execution_id)
            _record_live_log(
                db,
                session_id,
                task_id,
                level,
                message,
                session_instance_id=session.instance_id,
                metadata=metadata_with_execution,
                task_execution_id=task_execution_id,
            )

        def _task_is_first_ordered() -> bool:
            return getattr(task, "plan_position", None) == 1

        def _project_has_blocked_after_task1() -> bool:
            if not _task_is_first_ordered() or not project:
                return False
            return (
                db.query(Task)
                .filter(
                    Task.project_id == project.id,
                    Task.plan_position.isnot(None),
                    Task.plan_position > 1,
                    Task.status.notin_([TaskStatus.DONE, TaskStatus.CANCELLED]),
                )
                .first()
                is not None
            )

        def _emit_task1_product_event(
            event_type: str,
            *,
            reason: Optional[str] = None,
            level: str = "INFO",
        ) -> None:
            if not _task_is_first_ordered():
                return
            emit_live(
                level,
                f"[ORCHESTRATION] Task 1 product metric: {event_type}",
                metadata={
                    "event_type": event_type,
                    "phase": "task1_product_metrics",
                    "reason": reason,
                    "plan_position": getattr(task, "plan_position", None),
                },
            )
            if (
                event_type == "task1_execution_failed"
                and _project_has_blocked_after_task1()
            ):
                emit_live(
                    "WARN",
                    "[ORCHESTRATION] Project is blocked after Task 1 failure",
                    metadata={
                        "event_type": "project_blocked_after_task1",
                        "phase": "task1_product_metrics",
                        "reason": reason,
                    },
                )

        execution_profile = (
            getattr(task, "execution_profile", None)
            or getattr(session, "default_execution_profile", None)
            or "full_lifecycle"
        )
        persisted_execution_profile = execution_profile
        execution_profile_source = _EXECUTION_PROFILE_SOURCE_TASK_ROW
        if _should_force_review_execution_profile(
            execution_profile,
            task.description if task else None,
            task.title if task else None,
            task.description if task else None,
        ):
            execution_profile = "review_only"
            execution_profile_source = _EXECUTION_PROFILE_SOURCE_REVIEW_HEURISTIC
            emit_live(
                "INFO",
                "[ORCHESTRATION] Task intent is inspection/review-oriented; using review_only execution profile",
                metadata={
                    "phase": "profile_selection",
                    "execution_profile": execution_profile,
                    "persisted_execution_profile": persisted_execution_profile,
                    "execution_profile_source": execution_profile_source,
                },
            )

        runs_in_canonical_baseline = bool(
            project
            and task
            and _should_execute_in_canonical_project_root(
                task,
                execution_profile,
                task.title if task else None,
                task.description if task else None,
            )
        )
        dispatch_project_dir = None
        if project and project.workspace_path:
            dispatch_project_dir = Path(
                resolve_project_workspace_path(project.workspace_path, project.name)
            )
            if task.task_subfolder and not runs_in_canonical_baseline:
                dispatch_project_dir = (
                    dispatch_project_dir / str(task.task_subfolder)
                ).resolve()
            # Carry the owning Project.id with the dispatch control-state root
            # so every dispatch-phase event resolves by identity, not by path.
            dispatch_project_dir = project_control_state_location(
                dispatch_project_dir, project.id, db=db
            )

        queued_event = None
        queued_at = None
        queue_latency_seconds = None
        if dispatch_project_dir:
            queued_event = _find_queued_event_for_dispatch(
                dispatch_project_dir=dispatch_project_dir,
                session_id=session_id,
                task_id=task_id,
                queued_event_id=queued_event_id,
            )
            queued_at = _parse_event_timestamp((queued_event or {}).get("timestamp"))
            if queued_at is not None:
                queue_latency_seconds = round(
                    (
                        datetime.now(timezone.utc) - _coerce_utc_datetime(queued_at)
                    ).total_seconds(),
                    3,
                )
        if settings.CONTROLLED_WORKER_IDENTITY_REQUIRED:
            expected_worker_binding = (
                context.get(CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY)
                if isinstance(context, dict)
                else None
            )
            if isinstance(expected_worker_binding, dict):
                identity_evidence = verify_controlled_worker_identity(
                    source_root=settings.WORKER_SOURCE_ROOT,
                    runtime_root=settings.RUNTIME_ROOT,
                    pin_path=settings.WORKER_CANDIDATE_PIN_PATH,
                    pin_protected_root=(
                        settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT
                        or settings.RUNTIME_ROOT
                    ),
                    expected_node_identity=settings.CONTROLLED_WORKER_NODE_IDENTITY,
                    expected_pid=os.getpid(),
                    expected_binding=expected_worker_binding,
                )
                identity_reason = (
                    None
                    if identity_evidence.identity_verified
                    else (
                        identity_evidence.reasons[0]
                        if identity_evidence.reasons
                        else "worker_identity_unverified"
                    )
                )
            else:
                identity_reason = "dispatch_worker_binding_missing"
            if identity_reason is not None:
                task_execution = get_task_execution(db, task_execution_id)
                if (
                    task_execution is not None
                    and task_execution.dispatch_state
                    not in {
                        "DONE",
                        "CANCELLED",
                        "REFUSED",
                    }
                ):
                    task_execution.dispatch_state = "REFUSED"
                    task_execution.dispatch_refusal_reason = (
                        "controlled_worker_identity_refused"
                    )
                    task_execution.dispatch_last_error = identity_reason[:1000]
                    task_execution.dispatch_lease_owner = None
                    task_execution.dispatch_lease_expires_at = None
                    db.commit()
                return _emit_dispatch_rejected(
                    reason=f"controlled_worker_identity_refused:{identity_reason}",
                    log_message=(
                        "[ORCHESTRATION] Rejected controlled dispatch because Worker identity was not fresh and bound"
                    ),
                    db=db,
                    session=session,
                    session_id=session_id,
                    task_id=task_id,
                    task_execution_id=task_execution_id,
                    dispatch_project_dir=dispatch_project_dir,
                    expected_session_instance_id=expected_session_instance_id,
                    celery_task_id=getattr(getattr(self, "request", None), "id", None),
                    queue_latency_seconds=queue_latency_seconds,
                    queued_event=queued_event,
                    emit_live=emit_live,
                    runtime_selection=runtime_selection,
                    continuation_dispatch=is_e3_continuation_dispatch,
                )
        stale_dispatch_reason = None
        if not is_e3_continuation_dispatch:
            stale_dispatch_reason = _should_reject_stale_dispatch_claim(
                dispatch_project_dir=dispatch_project_dir,
                session_id=session_id,
                task_id=task_id,
                queued_event=queued_event,
                queue_latency_seconds=queue_latency_seconds,
                resume_checkpoint_name=resume_checkpoint_name,
            )
        if stale_dispatch_reason:
            task_execution = get_task_execution(db, task_execution_id)
            if (
                task_execution is not None
                and task_execution.status == TaskStatus.PENDING
            ):
                mark_execution_cancelled(
                    task=None,
                    task_execution=task_execution,
                    completed_at=datetime.now(timezone.utc),
                )
            db.commit()
            return _emit_dispatch_rejected(
                reason=stale_dispatch_reason,
                log_message=f"[ORCHESTRATION] Rejected stale queued dispatch before claim: {stale_dispatch_reason}",
                db=db,
                session=session,
                session_id=session_id,
                task_id=task_id,
                task_execution_id=task_execution_id,
                dispatch_project_dir=dispatch_project_dir,
                expected_session_instance_id=expected_session_instance_id,
                celery_task_id=getattr(getattr(self, "request", None), "id", None),
                queue_latency_seconds=queue_latency_seconds,
                queued_event=queued_event,
                emit_live=emit_live,
                runtime_selection=runtime_selection,
                continuation_dispatch=False,
            )

        session_task_link = _get_latest_session_task_link(db, session_id, task_id)
        task_execution = get_task_execution(db, task_execution_id)
        claim_ok = False
        claim_reason = "unclaimed"
        claim_started_at = None
        delivery_retry_count = getattr(getattr(self, "request", None), "retries", 0)
        managed_same_attempt_capacity_continuation = (
            is_e3_continuation_dispatch
            and task_execution is not None
            and task_execution.dispatch_state is not None
            and continuation_kind in {"celery_retry", "backend_capacity"}
        )

        # Refuse a managed retry-count mismatch before asking the capacity
        # backend for a slot. The atomic continuation claim below repeats this
        # comparison against the refreshed durable Session marker.
        if (
            is_e3_continuation_dispatch
            and task_execution is not None
            and task_execution.dispatch_state is not None
            and not continuation_transport_retry_count_matches(
                continuation_kind,
                continuation_retry_count,
                delivery_retry_count,
            )
        ):
            db.rollback()
            return _emit_dispatch_rejected(
                reason="continuation_transport_retry_count_mismatch",
                log_message=(
                    "[ORCHESTRATION] Rejected managed continuation with mismatched "
                    "Celery transport retry count"
                ),
                db=db,
                session=session,
                session_id=session_id,
                task_id=task_id,
                task_execution_id=task_execution_id,
                dispatch_project_dir=dispatch_project_dir,
                expected_session_instance_id=expected_session_instance_id,
                celery_task_id=getattr(getattr(self, "request", None), "id", None),
                queue_latency_seconds=queue_latency_seconds,
                queued_event=queued_event,
                emit_live=emit_live,
                runtime_selection=runtime_selection,
                continuation_dispatch=True,
                continuation_task_id=continuation_task_id,
                continuation_kind=continuation_kind,
                continuation_retry_count=continuation_retry_count,
                continuation_transport_retry_count=delivery_retry_count,
            )

        # Capacity admission precedes the committed logical claim. A
        # continuation tentatively claims inside an uncommitted transaction
        # while checking the slot, so a marker cannot rotate between admission
        # and claim; a blocked slot rolls the tentative claim back.
        _capacity_backend = _capacity_admission_backend(_resolved_execution_backend)
        _capacity_governed = (
            _capacity_backend is not None
            and _capacity_backend.capabilities.max_parallel_sessions is not None
        )
        if _capacity_governed:
            if is_e3_continuation_dispatch:
                # Discard Worker identity/configuration reads and begin the
                # claim transaction before resource acquisition. This makes
                # the marker check authoritative through the capacity
                # decision, not just a potentially stale ORM preflight.
                db.rollback()
                begin_atomic_claim_transaction(db)
                capacity_claim_result = _claim_continuation_for_worker(
                    db=db,
                    session_id=session_id,
                    task_id=task_id,
                    instance_id=expected_session_instance_id,
                    continuation_task_id=continuation_task_id,
                    continuation_kind=continuation_kind,
                    task_execution_id=task_execution_id,
                    retry_count=continuation_retry_count,
                    celery_task_id=getattr(getattr(self, "request", None), "id", None),
                    delivery_retry_count=delivery_retry_count,
                    commit=False,
                )
                if not capacity_claim_result.accepted:
                    db.rollback()
                    _refusal_reason = capacity_claim_result.reason
                    capacity_claim_result = None
                    return _emit_dispatch_rejected(
                        reason=_refusal_reason,
                        log_message=(
                            "[ORCHESTRATION] Rejected capacity continuation before "
                            f"slot acquisition: {_refusal_reason}"
                        ),
                        db=db,
                        session=session,
                        session_id=session_id,
                        task_id=task_id,
                        task_execution_id=task_execution_id,
                        dispatch_project_dir=dispatch_project_dir,
                        expected_session_instance_id=expected_session_instance_id,
                        celery_task_id=getattr(
                            getattr(self, "request", None), "id", None
                        ),
                        queue_latency_seconds=queue_latency_seconds,
                        queued_event=queued_event,
                        emit_live=emit_live,
                        runtime_selection=runtime_selection,
                        continuation_dispatch=True,
                        continuation_task_id=continuation_task_id,
                        continuation_kind=continuation_kind,
                        continuation_retry_count=continuation_retry_count,
                        continuation_transport_retry_count=delivery_retry_count,
                    )

            try:
                from app.services.agents.backend_concurrency import (
                    acquire_backend_slot,
                    build_owner_evidence,
                    make_redis_client,
                )

                _backend_slot_redis = make_redis_client()
                _backend_slot_backend_id = _capacity_backend.name
                (
                    _slot_worker_instance_id,
                    _slot_worker_hostname,
                    _slot_process_start_identity,
                    _slot_worker_pid,
                ) = _runtime_worker_identity()
                _slot_owner_evidence = build_owner_evidence(
                    session_id=session_id,
                    task_execution_id=task_execution_id,
                    worker_hostname=_slot_worker_hostname,
                    worker_pid=_slot_worker_pid,
                    worker_process_start_identity=_slot_process_start_identity,
                )
                _backend_slot_owner_evidence = json.dumps(
                    _slot_owner_evidence, sort_keys=True
                )
                _backend_slot_acquisition_attempted = True
                _backend_slot_acquired = acquire_backend_slot(
                    _backend_slot_redis,
                    _capacity_backend.name,
                    session_id,
                    max_slots=settings.LOCAL_OPENCLAW_MAX_PARALLEL_SESSIONS,
                    # Phase 22B-1X1: retain the existing owner evidence so a
                    # force-terminated worker's slot can be reconciled.
                    owner_evidence=_slot_owner_evidence,
                )
                _backend_slot_acquisition_attempted = False
            except Exception as _redis_exc:
                if managed_same_attempt_capacity_continuation:
                    rollback_status = "rolled_back"
                    try:
                        # The continuation claim is tentative until Redis
                        # positively confirms capacity. Release SQLite's writer
                        # reservation before attempting owner-fenced cleanup.
                        db.rollback()
                    except Exception as _rollback_exc:
                        rollback_status = (
                            f"rollback_error:{_rollback_exc.__class__.__name__}"
                        )
                    capacity_claim_result = None
                    _backend_slot_acquired = False
                    cleanup_status = "not_needed_before_slot_acquisition"
                    if (
                        _backend_slot_acquisition_attempted
                        and _backend_slot_redis is not None
                        and _backend_slot_backend_id
                        and _backend_slot_owner_evidence is not None
                    ):
                        try:
                            released = _release_backend_slot_safely(
                                _backend_slot_redis,
                                _backend_slot_backend_id,
                                session_id=session_id,
                                task_execution_id=task_execution_id,
                                expected_owner_evidence=_backend_slot_owner_evidence,
                            )
                            cleanup_status = (
                                "released"
                                if released is True
                                else (
                                    "release_error"
                                    if released is None
                                    else "owner_not_confirmed_or_slot_absent"
                                )
                            )
                        except Exception as _cleanup_exc:
                            cleanup_status = (
                                f"release_error:{_cleanup_exc.__class__.__name__}"
                            )
                    _backend_slot_acquisition_attempted = False
                    capacity_acquisition_uncertain = True
                    failure_message = (
                        "managed_capacity_acquisition_uncertain: "
                        f"backend={_backend_slot_backend_id or _resolved_execution_backend}; "
                        f"rollback={rollback_status}; cleanup={cleanup_status}; "
                        f"redis_error={_redis_exc.__class__.__name__}: {_redis_exc}"
                    )
                    logger.error(
                        "[ORCHESTRATION] %s",
                        failure_message,
                    )
                    raise RuntimeError(failure_message) from _redis_exc
                logger.warning(
                    "[ORCHESTRATION] Redis slot acquisition error (non-fatal, proceeding): %s",
                    _redis_exc,
                )
                _backend_slot_acquired = True  # preserve existing fail-open policy

            if not _backend_slot_acquired:
                if capacity_claim_result is not None:
                    # Restore retry_pending/PENDING state before scheduling the
                    # durable capacity continuation.
                    db.rollback()
                    capacity_claim_result = None
                if task_execution is not None:
                    update_execution_failure_metadata(
                        db,
                        task_execution.id,
                        failure_category="backend_capacity_limit",
                        backend_id=_capacity_backend.name,
                    )
                capacity_retry_count, capacity_retry_exhausted = (
                    backend_capacity_retry_state(
                        getattr(self, "request", None),
                        BACKEND_CAPACITY_RETRY_MAX_RETRIES,
                    )
                )
                if (
                    is_e3_continuation_dispatch
                    and continuation_kind == "backend_capacity"
                    and continuation_retry_count != capacity_retry_count
                ):
                    db.rollback()
                    return _emit_dispatch_rejected(
                        reason="capacity_retry_count_mismatch",
                        log_message=(
                            "[ORCHESTRATION] Rejected capacity continuation with "
                            "mismatched Celery retry count"
                        ),
                        db=db,
                        session=session,
                        session_id=session_id,
                        task_id=task_id,
                        task_execution_id=task_execution_id,
                        dispatch_project_dir=dispatch_project_dir,
                        expected_session_instance_id=expected_session_instance_id,
                        celery_task_id=getattr(
                            getattr(self, "request", None), "id", None
                        ),
                        queue_latency_seconds=queue_latency_seconds,
                        queued_event=queued_event,
                        emit_live=emit_live,
                        runtime_selection=runtime_selection,
                        continuation_dispatch=True,
                        continuation_task_id=continuation_task_id,
                        continuation_kind=continuation_kind,
                        continuation_retry_count=continuation_retry_count,
                    )
                emit_live(
                    "ERROR" if capacity_retry_exhausted else "WARN",
                    (
                        f"[ORCHESTRATION] Backend '{_capacity_backend.name}' at capacity; "
                        + (
                            "retry budget exhausted"
                            if capacity_retry_exhausted
                            else "retrying dispatch"
                        )
                    ),
                    metadata={
                        "phase": "slot_acquisition",
                        "reason": "backend_capacity_limit",
                        "backend_id": _capacity_backend.name,
                        "failure_category": "backend_capacity_limit",
                        "retry_count": capacity_retry_count,
                        "max_retries": BACKEND_CAPACITY_RETRY_MAX_RETRIES,
                        "retry_budget_exhausted": capacity_retry_exhausted,
                    },
                )
                capacity_failure_reason = (
                    f"Backend '{_capacity_backend.name}' remained at capacity after "
                    f"{BACKEND_CAPACITY_RETRY_MAX_RETRIES} retries"
                )
                if capacity_retry_exhausted:
                    finalize_logical_failure(
                        db,
                        session,
                        task_execution=task_execution,
                        failure_reason=capacity_failure_reason,
                    )
                    db.commit()
                    close_task_workflow(
                        db, task_execution_id, reason="backend_capacity_exhausted"
                    )
                    return {
                        "status": "failed",
                        "reason": "backend_capacity_limit",
                        "retry_budget_exhausted": True,
                    }

                prepare_backend_capacity_retry(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=task_execution,
                    backend_id=_capacity_backend.name,
                )
                capacity_retry_eta = datetime.now(timezone.utc) + timedelta(seconds=15)
                try:
                    capacity_identity = schedule_continuation(
                        db,
                        session,
                        task_id=task_id,
                        task_execution=task_execution,
                        continuation_kind="backend_capacity",
                        retry_count=capacity_retry_count + 1,
                        retry_eta=capacity_retry_eta,
                    )
                except LifecycleTransitionError as capacity_transition_error:
                    if (
                        capacity_transition_error.reason
                        != "capacity_wait_active_execution"
                    ):
                        raise
                    # Another delivery won the logical claim while this
                    # worker was waiting for capacity.  There is no retry to
                    # schedule and no failed attempt to write; release is
                    # handled by finally and reject this duplicate safely.
                    db.rollback()
                    return _emit_dispatch_rejected(
                        reason=capacity_transition_error.reason,
                        log_message=(
                            "[ORCHESTRATION] Rejected capacity wait because "
                            "another execution is active"
                        ),
                        db=db,
                        session=session,
                        session_id=session_id,
                        task_id=task_id,
                        task_execution_id=task_execution_id,
                        dispatch_project_dir=dispatch_project_dir,
                        expected_session_instance_id=expected_session_instance_id,
                        celery_task_id=getattr(
                            getattr(self, "request", None), "id", None
                        ),
                        queue_latency_seconds=queue_latency_seconds,
                        queued_event=queued_event,
                        emit_live=emit_live,
                        runtime_selection=runtime_selection,
                        continuation_dispatch=is_e3_continuation_dispatch,
                        continuation_task_id=continuation_task_id,
                        continuation_kind=continuation_kind,
                        continuation_retry_count=continuation_retry_count,
                    )
                managed_capacity_kwargs = None
                if isinstance(getattr(task_execution, "dispatch_state", None), str):
                    # A managed attempt waits with its persisted invocation.
                    # Validate before the marker commits so a refused
                    # invocation leaves no continuation and is not published.
                    db.flush()
                    managed_capacity_kwargs, managed_capacity_refusal = (
                        managed_continuation_retry_arguments(db, task_execution)
                    )
                    if managed_capacity_refusal is not None:
                        db.rollback()
                        return _emit_dispatch_rejected(
                            reason=f"managed_retry_refused:{managed_capacity_refusal}",
                            log_message=(
                                "[ORCHESTRATION] Rejected capacity wait because the "
                                "persisted invocation cannot be replayed"
                            ),
                            db=db,
                            session=session,
                            session_id=session_id,
                            task_id=task_id,
                            task_execution_id=task_execution_id,
                            dispatch_project_dir=dispatch_project_dir,
                            expected_session_instance_id=expected_session_instance_id,
                            celery_task_id=getattr(
                                getattr(self, "request", None), "id", None
                            ),
                            queue_latency_seconds=queue_latency_seconds,
                            queued_event=queued_event,
                            emit_live=emit_live,
                            runtime_selection=runtime_selection,
                            continuation_dispatch=is_e3_continuation_dispatch,
                            continuation_task_id=continuation_task_id,
                            continuation_kind=continuation_kind,
                            continuation_retry_count=continuation_retry_count,
                        )
                # The lifecycle commit is deliberately separate from broker
                # publication.  Event persistence may fail independently but
                # must never be the only durable source of retry intent.
                db.commit()
                # From this point onward the committed marker is the source
                # of truth even if event/log persistence or broker
                # publication fails.
                capacity_retry_scheduled = True
                capacity_queued_event_id = queued_event_id
                if dispatch_project_dir:
                    try:
                        capacity_event = _append_orchestration_event(
                            project_dir=dispatch_project_dir,
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.TASK_QUEUED,
                            details={
                                "dispatch_kind": "e4_backend_capacity",
                                "session_instance_id": capacity_identity.instance_id,
                                "continuation_task_id": capacity_identity.continuation_task_id,
                                "continuation_kind": capacity_identity.continuation_kind,
                                "continuation_retry_count": capacity_identity.retry_count,
                                "task_execution_id": capacity_identity.task_execution_id,
                                "backend_id": _capacity_backend.name,
                                "retry_eta": capacity_retry_eta.isoformat(),
                            },
                        )
                        capacity_queued_event_id = (capacity_event or {}).get(
                            "event_id", capacity_queued_event_id
                        )
                    except Exception as _capacity_event_error:
                        logger.warning(
                            "[E4] Capacity continuation event persistence failed: %s",
                            _capacity_event_error,
                        )
                try:
                    emit_live(
                        "WARN",
                        "[ORCHESTRATION] Backend capacity continuation committed",
                        metadata={
                            "phase": "slot_acquisition",
                            "dispatch_kind": "e4_backend_capacity",
                            "backend_id": _capacity_backend.name,
                            "continuation_task_id": capacity_identity.continuation_task_id,
                            "continuation_kind": capacity_identity.continuation_kind,
                            "continuation_retry_count": capacity_identity.retry_count,
                            "task_execution_id": capacity_identity.task_execution_id,
                            "retry_eta": capacity_retry_eta.isoformat(),
                        },
                    )
                except Exception as _capacity_log_error:
                    logger.warning(
                        "[E4] Capacity continuation log persistence failed: %s",
                        _capacity_log_error,
                    )
                db.commit()
                if managed_capacity_kwargs is not None:
                    # Same kwargs E8 republishes, under the persisted Celery
                    # identity; request kwargs are never authoritative here.
                    raise self.retry(
                        countdown=15,
                        max_retries=BACKEND_CAPACITY_RETRY_MAX_RETRIES,
                        args=(),
                        kwargs=managed_capacity_kwargs,
                        task_id=task_execution.dispatch_celery_task_id,
                    )
                request_kwargs = getattr(getattr(self, "request", None), "kwargs", None)
                if isinstance(request_kwargs, dict):
                    capacity_retry_kwargs = dict(request_kwargs)
                else:
                    capacity_retry_kwargs = {
                        "session_id": session_id,
                        "task_id": task_id,
                        "prompt": prompt,
                        "timeout_seconds": timeout_seconds,
                        "context": context,
                        "resume_checkpoint_name": resume_checkpoint_name,
                        "planning_backend_override": planning_backend_override,
                        "planning_escalation_metadata": planning_escalation_metadata,
                    }
                capacity_retry_kwargs.update(
                    {
                        "expected_session_instance_id": capacity_identity.instance_id,
                        "task_execution_id": capacity_identity.task_execution_id,
                        "queued_event_id": capacity_queued_event_id,
                        "continuation_task_id": capacity_identity.continuation_task_id,
                        "continuation_kind": capacity_identity.continuation_kind,
                        "continuation_retry_count": capacity_identity.retry_count,
                    }
                )
                raise self.retry(
                    countdown=15,
                    max_retries=BACKEND_CAPACITY_RETRY_MAX_RETRIES,
                    kwargs=capacity_retry_kwargs,
                )

        if capacity_claim_result is not None:
            db.commit()
            claim_ok = True
            claim_reason = capacity_claim_result.reason
            continuation_claimed = True
            capacity_claim_result = None
            session = (
                db.query(SessionModel).filter(SessionModel.id == session_id).first()
            )
            task = db.query(Task).filter(Task.id == task_id).first()
            task_execution = get_task_execution(db, task_execution_id)
            session_task_link = _get_latest_session_task_link(db, session_id, task_id)
            claim_started_at = datetime.now(timezone.utc)

        if is_e3_continuation_dispatch and not claim_ok:
            claim_result = _claim_continuation_for_worker(
                db=db,
                session_id=session_id,
                task_id=task_id,
                instance_id=expected_session_instance_id,
                continuation_task_id=continuation_task_id,
                continuation_kind=continuation_kind,
                task_execution_id=task_execution_id,
                retry_count=continuation_retry_count,
                celery_task_id=getattr(getattr(self, "request", None), "id", None),
                delivery_retry_count=delivery_retry_count,
            )
            claim_ok = claim_result.accepted
            claim_reason = claim_result.reason
            if claim_ok:
                continuation_claimed = True
                session = (
                    db.query(SessionModel).filter(SessionModel.id == session_id).first()
                )
                task = db.query(Task).filter(Task.id == task_id).first()
                task_execution = get_task_execution(db, task_execution_id)
                session_task_link = _get_latest_session_task_link(
                    db, session_id, task_id
                )
                claim_started_at = datetime.now(timezone.utc)
        elif not is_e3_continuation_dispatch:
            for claim_attempt in range(1):
                session = (
                    db.query(SessionModel).filter(SessionModel.id == session_id).first()
                )
                task = db.query(Task).filter(Task.id == task_id).first()
                session_task_link = _get_latest_session_task_link(
                    db, session_id, task_id
                )
                if not session or not task:
                    claim_reason = "session_or_task_not_found"
                    break
                claim_ok, claim_reason, claim_started_at, session_task_link = (
                    _claim_queued_task_for_worker(
                        db=db,
                        session=session,
                        task=task,
                        session_task_link=session_task_link,
                        expected_session_instance_id=expected_session_instance_id,
                        task_execution_id=task_execution_id,
                        celery_task_id=getattr(
                            getattr(self, "request", None), "id", None
                        ),
                    )
                )
                if claim_ok or claim_reason == "session_instance_changed":
                    break
        if not claim_ok:
            task_execution = get_task_execution(db, task_execution_id)
            if (
                not is_e3_continuation_dispatch
                and claim_reason == "task_not_claimable:running"
                and task_execution is not None
                and task_execution.status == TaskStatus.RUNNING
            ):
                from app.services.session.recovery_coordinator import (
                    inspect_running_claim,
                )

                inspect_running_claim(
                    db,
                    session_id=session_id,
                    task_id=task_id,
                    execution_id=task_execution.id,
                    stale_after_seconds=2100,
                )
            elif (
                task_execution is not None
                and claim_reason.startswith("workflow_identity_refused:")
                and task_execution.dispatch_state == "READY"
            ):
                task_execution.dispatch_state = "REFUSED"
                task_execution.dispatch_refusal_reason = claim_reason[:255]
                task_execution.dispatch_last_error = claim_reason[:1000]
                task_execution.dispatch_lease_owner = None
                task_execution.dispatch_lease_expires_at = None
            db.commit()
            return _emit_dispatch_rejected(
                reason=claim_reason,
                log_message=f"[ORCHESTRATION] Rejected stale or duplicate task dispatch: {claim_reason}",
                db=db,
                session=session,
                session_id=session_id,
                task_id=task_id,
                task_execution_id=task_execution_id,
                dispatch_project_dir=dispatch_project_dir,
                expected_session_instance_id=expected_session_instance_id,
                celery_task_id=getattr(getattr(self, "request", None), "id", None),
                queue_latency_seconds=queue_latency_seconds,
                queued_event=queued_event,
                emit_live=emit_live,
                runtime_selection=runtime_selection,
                continuation_dispatch=is_e3_continuation_dispatch,
                continuation_task_id=continuation_task_id,
                continuation_kind=continuation_kind,
                continuation_retry_count=continuation_retry_count,
                continuation_transport_retry_count=delivery_retry_count,
            )

        # ER4: freeze the generation this dispatch actually claimed. Every
        # later lifecycle handoff is fenced on this exact value so an old
        # worker cannot reconcile a newer Session generation.
        _claimed_session_instance_id = session.instance_id
        if task_execution is not None:
            db.refresh(task_execution)
        task_execution = get_task_execution(db, task_execution_id)

        claimed_details = _build_claimed_details(
            session_instance_id=session.instance_id,
            expected_session_instance_id=expected_session_instance_id,
            celery_task_id=getattr(getattr(self, "request", None), "id", None),
            task_execution_id=task_execution_id,
            dispatch_project_dir=dispatch_project_dir,
            queue_latency_seconds=queue_latency_seconds,
            queued_event=queued_event,
            runtime_selection=runtime_selection,
            continuation_task_id=continuation_task_id,
            continuation_kind=continuation_kind,
            continuation_retry_count=continuation_retry_count,
        )
        if dispatch_project_dir:
            _append_orchestration_event(
                project_dir=dispatch_project_dir,
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.TASK_CLAIMED,
                details=claimed_details,
            )
        emit_live(
            "INFO",
            "[ORCHESTRATION] Worker claimed queued task dispatch",
            metadata=claimed_details,
        )

        # Initialize orchestration state with new workspace architecture
        # Structure: workspace_root / project_workspace / task_subfolder

        orchestration_state = OrchestrationState(
            session_id=str(session_id),
            task_description=prompt,
            project_name=project.name if project else "",
            project_context=context.get("project_context", "") if context else "",
            task_id=task_id,  # Pass task ID for subfolder generation
            intent_mode=intent_mode,
            planner_contract=planner_contract,
            project_id=project.id if project else None,
        )

        # If project has workspace_path configured, use it
        if project and project.workspace_path:
            workspace_path = str(
                resolve_project_workspace_path(project.workspace_path, project.name)
            )

            orchestration_state._workspace_path_override = workspace_path

            if not runs_in_canonical_baseline and task.task_subfolder:
                # ✅ Subfolder already locked from a previous run — use it
                # unconditionally so all cycles land in the same directory.
                orchestration_state._task_subfolder_override = task.task_subfolder
                logger.info(
                    "[ORCHESTRATION] Reusing locked task subfolder '%s' for task %s",
                    task.task_subfolder,
                    task_id,
                )
            elif not runs_in_canonical_baseline:
                # First run: generate a stable slug and persist it immediately.
                task_title_slug = build_task_subfolder_name(task.title, task_id)

                # Resolve collisions once, then freeze.
                subfolder_name = task_title_slug
                for counter in range(1, MAX_SUBFOLDER_COLLISION_ATTEMPTS + 1):
                    existing_task = (
                        db.query(Task)
                        .filter(
                            Task.project_id == session.project_id,
                            Task.task_subfolder == subfolder_name,
                            Task.id != task_id,  # exclude self
                        )
                        .first()
                    )
                    if not existing_task:
                        break
                    subfolder_name = f"{task_title_slug}-{counter}"
                else:
                    subfolder_name = f"{task_title_slug}-{task_id}"

                task.task_subfolder = subfolder_name
                db.commit()
                orchestration_state._task_subfolder_override = subfolder_name
                logger.info(
                    "[ORCHESTRATION] Locked new task subfolder '%s' for task %s",
                    subfolder_name,
                    task_id,
                )
        is_resume_execution = bool(resume_checkpoint_name)
        task_service = TaskService(db)
        if runs_in_canonical_baseline and project:
            # Phase 23D-2: build the one RuntimeExecutorContext (non-sandboxed
            # here; the sandboxed branch below rebuilds and overwrites it once
            # RUNTIME_WORKSPACE_ENABLED redirection is known) and set
            # orchestration_state._project_dir_override *before* the mutation
            # lock is attempted. Without this, a failure at lock acquisition
            # (e.g. a concurrent auto-advance/auto-recovery dispatch for the
            # same project) leaves _project_dir_override unset, and
            # OrchestrationState.project_dir's own fallback
            # (project_workspace_path / f"task-{task_id}") then silently
            # creates a real task-N subfolder directly in the tracked Project
            # Workspace on the failure path -- a RuntimeExecutorContext
            # bypass, not a redesign of what happens on success.
            _early_baseline_dir = task_service.get_project_root(project)
            _runtime_context = _build_runtime_executor_context(
                sandbox=None,
                project_workspace=_early_baseline_dir,
                executor=_resolved_execution_backend,
                project_id=project.id,
                task_execution_id=task_execution_id,
            )
            orchestration_state._project_dir_override = str(
                _runtime_context.runtime_workspace
            )
            mutation_lock_context = project_mutation_lock(
                project_id=project.id,
                project_root=_early_baseline_dir,
                operation="execute_canonical_root_task",
                owner=f"session:{session_id}:task:{task_id}:execution:{task_execution_id}",
            )
            mutation_lock_context.__enter__()
            project_mutation_lock_context = mutation_lock_context

        if runs_in_canonical_baseline and project:
            # Review mutations commit under this same lock. Refresh the ORM
            # identity map after acquiring it so a pre-lock read cannot grant
            # execution authority over a newer Request Changes decision.
            task, session, task_execution = _refresh_worker_admission_state(
                db,
                task_id=task_id,
                session_id=session_id,
                task_execution_id=task_execution_id,
            )
        (
            acceptance_task_prompt,
            acceptance_authority_status,
            prompt,
        ) = _resolve_worker_acceptance_authority(
            db,
            task=task,
            session=session,
            task_execution=task_execution,
            task_execution_id=task_execution_id,
            session_id=session_id,
            task_id=task_id,
            prompt=prompt,
            expected_session_instance_id=_claimed_session_instance_id,
            celery_task_id=getattr(getattr(self, "request", None), "id", None),
            continuation_claimed=continuation_claimed,
            continuation_kind=continuation_kind,
        )
        # The orchestration state was allocated before the lock so a lock
        # acquisition failure cannot fall back to a task-subfolder path. Its
        # authoritative task text is updated only after admission resolves.
        orchestration_state.task_description = prompt
        # Phase 40E-4R3B-1: under enforcement the claimed attempt must own an
        # OPEN workflow bound in this generation, refused before any provider
        # request (retry-exempt). Disabled: None, with no database access.
        _workflow_identity = require_dispatch_identity(
            db,
            task_execution=task_execution,
            session_instance_id=_claimed_session_instance_id,
        )
        if project:
            task_service.ensure_project_gitignore_guard(project)
        if runs_in_canonical_baseline and project:
            canonical_baseline_dir = task_service.get_project_baseline_dir(project)
            canonical_baseline_dir.mkdir(parents=True, exist_ok=True)
            if settings.RUNTIME_WORKSPACE_ENABLED:
                # Phase 23D-2: resume executions (checkpoint resume, recovery
                # auto-resume) now allocate through this exact same branch as
                # fresh dispatch. Under the flag, the interrupted attempt's
                # own sandbox was already disposed (discard-on-dispose, no
                # promotion yet), so there is no prior workspace state to
                # preserve by running in the Project Workspace -- executing
                # there instead was the one remaining RUNTIME_WORKSPACE_ENABLED
                # bypass (Phase 23D-1 §8). The resume's fresh worktree carries
                # HEAD; the existing checkpoint workspace-compatibility check
                # downgrades to a replan if the saved plan's files are absent.
                # Phase 23C: redirect execution into an allocated Task
                # Execution Sandbox instead of the Project Workspace itself.
                # maybe_allocate_runtime_workspace raises TaskSandboxError on
                # failure, which propagates to the existing outer exception
                # handler -- no fallback execution in the Project Workspace
                # on a failed allocation.
                runtime_root = get_effective_runtime_root(db)
                _runtime_sandbox = _maybe_allocate_runtime_workspace(
                    enabled=True,
                    project_id=project.id,
                    task_execution_id=task_execution_id,
                    canonical_baseline_dir=canonical_baseline_dir,
                    executor=_resolved_execution_backend,
                    runtime_root=runtime_root,
                )
                _runtime_sandbox_project_root = canonical_baseline_dir
                _runtime_context = _build_runtime_executor_context(
                    sandbox=_runtime_sandbox,
                    project_workspace=canonical_baseline_dir,
                    executor=_resolved_execution_backend,
                    project_id=project.id,
                    task_execution_id=task_execution_id,
                    runtime_root=runtime_root,
                )
                orchestration_state._project_dir_override = str(
                    _runtime_context.runtime_workspace
                )
                logger.info(
                    "[ORCHESTRATION] Redirecting task %s from Project Workspace %s "
                    "to Runtime Workspace %s",
                    task_id,
                    canonical_baseline_dir,
                    _runtime_sandbox.path,
                )
                runtime_metadata_fields = {
                    "project_workspace": str(canonical_baseline_dir),
                    "runtime_workspace": str(_runtime_sandbox.path),
                    "runtime_root": str(runtime_root),
                    "runtime_state": _runtime_sandbox.read_metadata().get(
                        "runtime_state"
                    ),
                    "runtime_schema_version": _RUNTIME_SCHEMA_VERSION,
                }
                emit_live(
                    "INFO",
                    (
                        "[ORCHESTRATION] Project Workspace "
                        f"{canonical_baseline_dir} -> Runtime Workspace "
                        f"{_runtime_sandbox.path}"
                    ),
                    metadata={
                        "phase": "runtime_workspace_allocated",
                        "workspace_mutation_skipped": True,
                        "reason": "runtime_workspace_is_execution_surface",
                        **runtime_metadata_fields,
                    },
                )
                _append_orchestration_event(
                    project_dir=project_control_state_location(
                        _runtime_sandbox.path,
                        project.id if project else None,
                        db=db,
                    ),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.RUNTIME_WORKSPACE_ALLOCATED,
                    details=runtime_metadata_fields,
                )
            elif is_resume_execution:
                # Flag off: resume keeps executing directly in the canonical
                # project root, preserving the current workspace state
                # (unchanged pre-23C behavior, via the shared context object).
                _runtime_context = _build_runtime_executor_context(
                    sandbox=None,
                    project_workspace=canonical_baseline_dir,
                    executor=_resolved_execution_backend,
                    project_id=project.id,
                    task_execution_id=task_execution_id,
                )
                orchestration_state._project_dir_override = str(
                    _runtime_context.runtime_workspace
                )
                emit_live(
                    "INFO",
                    "[ORCHESTRATION] Resume requested; using the canonical project root and skipping pre-run baseline rebuild to preserve the current workspace",
                    metadata={
                        "phase": "resume",
                        "baseline_path": str(canonical_baseline_dir),
                        "workspace_mutation_skipped": True,
                        "reason": "resume_preserve_workspace",
                    },
                )
            else:
                _runtime_context = _build_runtime_executor_context(
                    sandbox=None,
                    project_workspace=canonical_baseline_dir,
                    executor=_resolved_execution_backend,
                    project_id=project.id,
                    task_execution_id=task_execution_id,
                )
                orchestration_state._project_dir_override = str(
                    _runtime_context.runtime_workspace
                )
                logger.info(
                    "[ORCHESTRATION] Using canonical project root for task %s at %s",
                    task_id,
                    canonical_baseline_dir,
                )
                emit_live(
                    "INFO",
                    (
                        "[ORCHESTRATION] Using the canonical project root as the live "
                        f"workspace and will execute in {canonical_baseline_dir}"
                    ),
                    metadata={
                        "phase": "canonical_workspace",
                        "workspace_path": str(canonical_baseline_dir),
                        "workspace_mutation_skipped": True,
                        "reason": "project_root_is_source_of_truth",
                    },
                )

        # Create the task workspace directory if it doesn't exist
        task_workspace = orchestration_state.project_dir
        # Phase 23D-2: the empty-workspace resume fallback below re-points
        # execution at the real project root; it must never fire while a Task
        # Execution Sandbox is the active execution surface.
        if (
            is_resume_execution
            and project
            and task
            and task.task_subfolder
            and _runtime_sandbox is None
        ):
            task_workspace_review = task_service.review_existing_workspace(
                project=project,
                current_task=task,
                target_dir=task_workspace,
            )
            if not task_workspace_review.get("has_existing_files"):
                project_root = task_service.get_project_root(project)
                project_root_review = task_service.review_existing_workspace(
                    project=project,
                    current_task=task,
                    target_dir=project_root,
                )
                if project_root_review.get("has_existing_files"):
                    orchestration_state._project_dir_override = str(project_root)
                    task_workspace = orchestration_state.project_dir
                    logger.warning(
                        "[ORCHESTRATION] Resume for task %s found an empty task workspace at %s; using populated project root %s instead",
                        task_id,
                        task.task_subfolder,
                        project_root,
                    )
                    emit_live(
                        "WARN",
                        (
                            "[ORCHESTRATION] Resume found no files in the task workspace "
                            f"`{task.task_subfolder}`; using the populated project root "
                            f"{project_root} instead"
                        ),
                        metadata={
                            "phase": "resume",
                            "empty_task_workspace": task.task_subfolder,
                            "fallback_project_root": str(project_root),
                        },
                    )
        if not os.path.exists(task_workspace):
            os.makedirs(task_workspace, exist_ok=True)
            logger.info("Created task workspace: %s", task_workspace)

        hydration_result = (
            task_service.hydrate_task_workspace(
                project, task, orchestration_state.project_dir
            )
            if project and task and not is_resume_execution
            else {"hydrated": False, "source_tasks": [], "files_copied": 0}
        )
        if hydration_result.get("hydrated"):
            logger.info(
                "[ORCHESTRATION] Hydrated workspace for task %s with %s files from prior tasks",
                task_id,
                hydration_result.get("files_copied", 0),
            )
            emit_live(
                "INFO",
                (
                    f"[ORCHESTRATION] Hydrated current workspace with {hydration_result.get('files_copied', 0)} "
                    "files from completed/promoted prior tasks"
                ),
                metadata={
                    "phase": "workspace_hydration",
                    "sources": hydration_result.get("source_tasks", []),
                },
            )
        elif is_resume_execution:
            emit_live(
                "INFO",
                "[ORCHESTRATION] Resume requested; skipped pre-run workspace hydration to preserve existing task files",
                metadata={
                    "phase": "resume",
                    "workspace_mutation_skipped": True,
                    "reason": "resume_preserve_workspace",
                },
            )

        workspace_snapshot_result: Optional[Dict[str, Any]] = None
        active_policy_name = get_effective_policy_profile(db=db)
        active_policy = get_policy_profile(active_policy_name)
        if project:
            snapshot_source_dir = orchestration_state.project_dir
            reuses_workspace_after_prior_attempt = bool(
                task_execution
                and int(getattr(task_execution, "attempt_number", 1) or 1) > 1
                and _runtime_sandbox is None
                and (is_resume_execution or is_e3_continuation_dispatch)
            )
            if reuses_workspace_after_prior_attempt:
                snapshot_source_dir = _reused_workspace_baseline_source(
                    db,
                    session_id=session_id,
                    task_id=task_id,
                    task_execution_id=task_execution_id,
                    target_dir=orchestration_state.project_dir,
                )
                if snapshot_source_dir is None:
                    # A second attempt can legitimately arrive before the
                    # first attempt ever materialized a workspace (for
                    # example, a durable recovery was admitted before any
                    # provider work).  There is no candidate content to
                    # attribute in an absent/empty workspace, so preserve the
                    # normal empty pre-run snapshot behavior.  If materialized
                    # files exist, the original baseline is required; taking
                    # the current workspace as a new baseline would silently
                    # trust interrupted candidate content.
                    workspace_review = task_service.review_existing_workspace(
                        project=project,
                        current_task=task,
                        target_dir=orchestration_state.project_dir,
                    )
                    if workspace_review.get("has_existing_files"):
                        raise RuntimeError(
                            "authoritative pre-run baseline unavailable for reused workspace"
                        )
                    snapshot_source_dir = orchestration_state.project_dir
            workspace_snapshot_result = _snapshot_workspace_before_run(
                task_service,
                project,
                task_id,
                orchestration_state.project_dir,
                task_execution_id=task_execution_id,
                preserve_project_root_rules=runs_in_canonical_baseline,
                source_dir=snapshot_source_dir,
            )
            if workspace_snapshot_result is not None:
                emit_live(
                    "INFO",
                    (
                        "[ORCHESTRATION] Captured workspace snapshot before execution "
                        f"({workspace_snapshot_result.get('files_copied', 0)} files)"
                    ),
                    metadata={
                        "phase": "workspace_snapshot",
                        "snapshot_path": workspace_snapshot_result.get("snapshot_path"),
                        "source_exists": workspace_snapshot_result.get("source_exists"),
                        "is_resume_execution": is_resume_execution,
                    },
                )

        restore_workspace_snapshot_if_needed = _build_dispatch_workspace_restore(
            db=db,
            session=session,
            expected_session_instance_id=_claimed_session_instance_id,
            project=project,
            session_id=session_id,
            task_id=task_id,
            task_execution_id=task_execution_id,
            orchestration_state=orchestration_state,
            policy_profile_name=active_policy.name,
            runs_in_canonical_baseline=runs_in_canonical_baseline,
            task_service=task_service,
            emit_live=emit_live,
            lock_already_held=runs_in_canonical_baseline,
            disposable_workspace=_runtime_sandbox is not None,
        )

        # Check if task has been running too long (safety check).
        # Skip this stale-run guard for explicit checkpoint resumes, otherwise a
        # legitimate resume after several minutes gets rejected before we even
        # load the saved orchestration state.
        if task.started_at and not is_resume_execution:
            time_since_start = datetime.now(timezone.utc) - _coerce_utc_datetime(
                task.started_at
            )
            if time_since_start.total_seconds() > STALE_RUN_GUARD_SECONDS:
                logger.warning(
                    "[ORCHESTRATION] Task %s already running for %s, marking as failed",
                    task_id,
                    time_since_start,
                )
                task_execution = get_task_execution(db, task_execution_id)
                mark_execution_failed(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=task_execution,
                    error_message=(
                        f"Task already running for {time_since_start}, "
                        "possible duplicate execution"
                    ),
                    completed_at=datetime.now(timezone.utc),
                )
                if task_execution is not None:
                    update_execution_failure_metadata(
                        db,
                        task_execution.id,
                        failure_category="lifecycle_inconsistency",
                        backend_id=_resolved_execution_backend,
                    )
                db.commit()
                raise Exception("Task timeout - already running too long")
        elif task.started_at and is_resume_execution:
            logger.info(
                "[ORCHESTRATION] Skipping stale-run timeout guard for task %s because resume checkpoint '%s' was requested",
                task_id,
                resume_checkpoint_name,
            )

        session_task_link = _get_latest_session_task_link(db, session_id, task_id)
        task_execution = get_task_execution(db, task_execution_id)

        # Backend capacity was acquired before this logical claim.  Keeping
        # the slot across the claim and execution is unchanged; the move only
        # prevents a capacity wait from being represented as Session=running.

        mark_execution_running(
            task=task,
            session_task_link=session_task_link,
            task_execution=task_execution,
            started_at=(
                claim_started_at or task.started_at or datetime.now(timezone.utc)
            ),
        )
        if task_execution is not None and hasattr(task_execution, "backend_id"):
            task_execution.backend_id = _resolved_execution_backend
        if task_execution is not None:
            try:
                if queued_at is not None:
                    task_execution.queued_at = queued_at
                if queue_latency_seconds is not None:
                    task_execution.queue_latency_seconds = queue_latency_seconds
            except Exception:
                pass
        db.commit()
        _write_project_state_snapshot(db, project, task, session_id)

        logger.info(
            "[ORCHESTRATION] Starting multi-step execution for task %s", task_id
        )
        emit_live(
            "INFO",
            f"[ORCHESTRATION] Starting multi-step execution for task {task_id}",
            metadata={"phase": "start"},
        )
        try:
            run_start_runtime_identity = _run_start_runtime_identity(
                db,
                runtime_selection,
                identity_projection,
            )
            _append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.TASK_STARTED,
                details={
                    "execution_profile": execution_profile,
                    "task_execution_id": task_execution_id,
                    "run_start_runtime_identity": run_start_runtime_identity,
                    "run_start_config_snapshot": run_start_runtime_identity["config"],
                },
            )
        except Exception as exc:
            logger.debug(
                "[ORCHESTRATION] Failed to record task-start event for task %s: %s",
                task_id,
                exc,
            )

        # Initialize the active runtime service
        runtime_service = create_agent_runtime(
            db, session_id, task_id, role=BackendRole.EXECUTION
        )
        if hasattr(runtime_service, "task_execution_id"):
            runtime_service.task_execution_id = task_execution_id
        attach_workflow_identity(
            runtime_service, _workflow_identity, BackendRole.EXECUTION
        )
        # Phase 23C/23D (F15): single resolved runtime path -- the execution
        # runtime must use the same Runtime Executor Context path already
        # set on orchestration_state.project_dir, not re-derive its own.
        _maybe_bind_runtime_cwd_override(runtime_service, _runtime_context)
        # Phase 23D (Goal 3): dynamically bind the executor's workspace to
        # the Runtime Executor Context. No-op for a non-sandboxed context
        # (Model A); raises OpenClawAgentSelectionError (fail closed) if a
        # sandboxed context cannot be bound -- never falls back to the
        # Project Workspace or a default agent.
        if hasattr(runtime_service, "bind_runtime_workspace"):
            runtime_service.bind_runtime_workspace(_runtime_context)
        runtime_metadata = (
            runtime_service.get_backend_metadata()
            if hasattr(runtime_service, "get_backend_metadata")
            else {}
        )
        planning_runtime_metadata = None
        use_configured_planning_runtime = should_use_configured_planning_runtime(
            planning_backend_override=planning_backend_override,
            planning_config=planning_configuration,
            execution_config=execution_configuration,
            resolved_planning_backend=resolved_planning_backend,
            resolved_execution_backend=_resolved_execution_backend,
        )
        if use_configured_planning_runtime:
            planning_runtime_service = create_agent_runtime(
                db,
                session_id,
                task_id,
                role=BackendRole.PLANNING,
                backend_override=planning_backend_override,
            )
            if hasattr(planning_runtime_service, "task_execution_id"):
                planning_runtime_service.task_execution_id = task_execution_id
            attach_workflow_identity(
                planning_runtime_service, _workflow_identity, BackendRole.PLANNING
            )
            # Planning is a separate role-owned runtime and must receive the
            # same immutable Runtime Executor Context as execution. Without
            # this binding, execute_task_with_streaming re-derived the
            # canonical Project root for the first planning call.
            _maybe_bind_runtime_cwd_override(planning_runtime_service, _runtime_context)
            if hasattr(planning_runtime_service, "bind_runtime_workspace"):
                planning_runtime_service.bind_runtime_workspace(_runtime_context)
            if hasattr(planning_runtime_service, "__dict__"):
                planning_runtime_service._disable_direct_planning = True
            planning_runtime_metadata = (
                planning_runtime_service.get_backend_metadata()
                if hasattr(planning_runtime_service, "get_backend_metadata")
                else {}
            )
            if planning_backend_override and session is not None:
                session.escalation_backend_id = planning_backend_override
            if planning_backend_override:
                emit_live(
                    "INFO",
                    "[ORCHESTRATION] Using operator-selected stronger planning lane for this task",
                    metadata={
                        "event_type": EventType.LANE_ESCALATION_TRIGGERED,
                        "phase": "planning",
                        "planning_backend_override": planning_backend_override,
                        **(planning_escalation_metadata or {}),
                    },
                )
            else:
                emit_live(
                    "INFO",
                    "[ORCHESTRATION] Using configured planning backend for this task",
                    metadata={
                        "phase": "planning",
                        "planning_backend": resolved_planning_backend,
                        "execution_backend": _resolved_execution_backend,
                        "planning_runtime": planning_runtime_metadata,
                    },
                )
        effective_guidance_planning_backend = (
            planning_backend_override or resolved_planning_backend
        )
        guidance_runtime_metadata = (
            planning_runtime_metadata
            if planning_runtime_metadata is not None
            else runtime_metadata
        )
        guidance_target = resolve_guidance_runtime_target(
            backend=effective_guidance_planning_backend,
            runtime_metadata=guidance_runtime_metadata,
            planning_backend=effective_guidance_planning_backend,
            execution_backend=_resolved_execution_backend,
        )
        guidance_backend = guidance_target["backend"]
        guidance_model_name = guidance_target["model_name"]
        guidance_model_family = guidance_target["model_family"]
        logger.info(
            "[HG_BACKEND] planning_backend=%s execution_backend=%s guidance_backend=%s model_name=%s model_family=%s",
            effective_guidance_planning_backend,
            _resolved_execution_backend,
            guidance_backend,
            guidance_model_name,
            guidance_model_family,
        )
        trace_context_manager = start_langfuse_observation(
            name="orchestrator-task-run",
            as_type="agent",
            input=build_text_trace_payload(prompt),
            metadata={
                "project_id": project.id if project else None,
                "project_name": project.name if project else None,
                "session_id": session_id,
                "task_id": task_id,
                "task_execution_id": task_execution_id,
                "execution_profile": execution_profile,
                "resume_checkpoint_name": resume_checkpoint_name,
                "backend": runtime_metadata.get("backend"),
                "model_family": runtime_metadata.get("model_family"),
                "adaptation_profile": runtime_metadata.get("adaptation_profile"),
            },
        )
        trace_observation = trace_context_manager.__enter__()
        if trace_observation is not None:
            logger.info(
                "[LANGFUSE] Started orchestration trace for session=%s task=%s backend=%s",
                session_id,
                task_id,
                runtime_metadata.get("backend") or "unknown",
            )
        elif langfuse_tracing_enabled():
            logger.warning(
                "[LANGFUSE] Tracing enabled but orchestration trace did not start for session=%s task=%s",
                session_id,
                task_id,
            )

        # Get session context
        session_context = asyncio.run(runtime_service.get_session_context())

        if project and project.workspace_path:
            # Phase 23C (Goal 4): when a Task Execution Sandbox is active,
            # validate against the Runtime Workspace only -- execution no
            # longer happens in the Project Workspace at all, so comparing
            # task_dir against it would be a false-positive contract failure.
            _contract_args = _resolve_workspace_contract_args(
                runtime_context=_runtime_context,
                project_workspace_path=Path(
                    resolve_project_workspace_path(project.workspace_path, project.name)
                ),
                task_subfolder=getattr(task, "task_subfolder", None),
                runs_in_canonical_baseline=runs_in_canonical_baseline,
            )
            workspace_contract = verify_workspace_contract(
                expected_root=_contract_args["expected_root"],
                task_dir=Path(orchestration_state.project_dir),
                expected_task_subfolder=_contract_args["expected_task_subfolder"],
                allow_project_root_task_dir=_contract_args[
                    "allow_project_root_task_dir"
                ],
                runtime_session_context=session_context,
            )
            if not workspace_contract.get("ok"):
                contract_error = "Workspace contract failed before execution: " + str(
                    workspace_contract.get("reason") or "unknown mismatch"
                )
                mark_execution_failed(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=task_execution,
                    error_message=contract_error,
                    completed_at=datetime.now(timezone.utc),
                    workspace_status="blocked",
                )
                if task_execution is not None:
                    update_execution_failure_metadata(
                        db,
                        task_execution.id,
                        failure_category="governance_hold",
                        backend_id=_resolved_execution_backend,
                    )
                mark_session_paused(
                    session,
                    alert_level="error",
                    alert_message=contract_error[:2000],
                )
                db.commit()
                contract_details = {
                    **workspace_contract,
                    "session_instance_id": session.instance_id,
                    **runtime_service.get_backend_metadata(),
                }
                _append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.WORKSPACE_CONTRACT_FAILED,
                    details=contract_details,
                )
                emit_live(
                    "ERROR",
                    f"[ORCHESTRATION] {contract_error}",
                    metadata=contract_details,
                )
                _write_project_state_snapshot(db, project, task, session_id)
                return {"status": "failed", "reason": "workspace_contract_failed"}

        checkpoint_service = CheckpointService(db)
        resumed_from_checkpoint = False

        def _clear_resume_execution_state(error_message: str) -> None:
            orchestration_state.plan = []
            orchestration_state.current_step_index = 0
            orchestration_state.debug_attempts = []
            orchestration_state.execution_results = []
            orchestration_state.changed_files = []
            orchestration_state.completion_repair_attempts = 0
            orchestration_state.execution_recovery_attempts = 0
            orchestration_state.execution_recovery_signature_hashes = []
            orchestration_state.status = OrchestrationStatus.PLANNING
            orchestration_state.abort_reason = ""
            task.steps = None
            task.current_step = 0
            mark_execution_running(
                task=task,
                session_task_link=session_task_link,
                task_execution=task_execution,
                started_at=task.started_at or datetime.now(timezone.utc),
            )
            mark_session_running(
                session,
                alert_level="warn",
                alert_message=error_message[:2000],
            )
            db.commit()

        if resume_checkpoint_name:
            checkpoint_data = checkpoint_service.load_resume_checkpoint(
                session_id=session_id, checkpoint_name=resume_checkpoint_name
            )
            requested_resume_checkpoint_name = (
                checkpoint_data.get("_requested_checkpoint_name")
                or resume_checkpoint_name
            )
            resolved_resume_checkpoint_name = (
                checkpoint_data.get("_resolved_checkpoint_name")
                or resume_checkpoint_name
            )
            if resolved_resume_checkpoint_name != requested_resume_checkpoint_name:
                _append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.CHECKPOINT_REDIRECTED,
                    details={
                        "requested_checkpoint_name": requested_resume_checkpoint_name,
                        "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                    },
                )
            explicit_resume_request = bool(requested_resume_checkpoint_name)
            prompt, resume_workspace_compatibility = _apply_checkpoint_payload(
                checkpoint_data,
                orchestration_state=orchestration_state,
                task=task,
                session_id=session_id,
                task_id=task_id,
                prompt=prompt,
                emit_live=emit_live,
            )
            if acceptance_authority_status != "unverified_legacy":
                # The admitted Task text is authoritative, not the copy a
                # checkpoint file happens to hold.
                prompt = orchestration_state.task_description
            source_continuity_unproven = bool(
                orchestration_state.plan
                and resume_workspace_compatibility.get("disposition")
                == "checkpoint_incompatible_source_continuity_unproven"
            )
            if source_continuity_unproven and _runtime_sandbox is not None:
                source_continuity_unproven = False
                resume_workspace_compatibility = {"compatible": True}
                _restart_plan_in_fresh_workspace(orchestration_state, emit_live)
            if source_continuity_unproven:
                recovery_error = (
                    "Checkpoint continuation refused: completed source mutations "
                    "cannot be proven present in this workspace. Preserve the "
                    "checkpoint and recover from an operator-selected safe baseline."
                )
                orchestration_state.status = OrchestrationStatus.ABORTED
                orchestration_state.abort_reason = recovery_error
                _append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.RESUME_WORKSPACE_DRIFT,
                    details={
                        "requested_checkpoint_name": requested_resume_checkpoint_name,
                        "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                        "compatibility": resume_workspace_compatibility,
                        "action": "refuse_checkpoint_continuation",
                    },
                )
                emit_live(
                    "ERROR",
                    f"[ORCHESTRATION] {recovery_error}",
                    metadata={
                        "phase": "resume",
                        "reason": resume_workspace_compatibility.get("reason"),
                        "disposition": resume_workspace_compatibility.get(
                            "disposition"
                        ),
                        "unproven_steps": resume_workspace_compatibility.get(
                            "unproven_steps", []
                        ),
                    },
                )
                mark_execution_failed(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=task_execution,
                    error_message=recovery_error,
                    completed_at=datetime.now(timezone.utc),
                )
                if task_execution is not None:
                    update_execution_failure_metadata(
                        db,
                        task_execution.id,
                        failure_category="recovery_incompatible",
                        backend_id=_resolved_execution_backend,
                    )
                mark_session_failed(session, alert_message=recovery_error[:2000])
                _write_project_state_snapshot(db, project, task, session_id)
                db.commit()
                return {
                    "status": "failed",
                    "reason": "checkpoint_source_continuity_unproven",
                    "checkpoint_preserved": True,
                }
            if orchestration_state.plan and not resume_workspace_compatibility.get(
                "compatible", True
            ):
                if not explicit_resume_request:
                    fallback_checkpoint_names = [
                        name
                        for name in ("autosave_latest", "autosave_error")
                        if name != resolved_resume_checkpoint_name
                    ]
                    fallback_applied = False
                    for fallback_name in fallback_checkpoint_names:
                        try:
                            fallback_data = checkpoint_service.load_checkpoint(
                                session_id, fallback_name
                            )
                        except Exception:
                            continue
                        prompt, fallback_compatibility = _apply_checkpoint_payload(
                            fallback_data,
                            orchestration_state=orchestration_state,
                            task=task,
                            session_id=session_id,
                            task_id=task_id,
                            prompt=prompt,
                            emit_live=emit_live,
                        )
                        if fallback_compatibility.get("compatible", True):
                            emit_live(
                                "WARN",
                                f"[ORCHESTRATION] Resume checkpoint drift detected; switching to compatible fallback checkpoint '{fallback_name}'",
                                metadata={
                                    "phase": "resume",
                                    "reason": "resume_workspace_drift_fallback",
                                    "requested_checkpoint_name": requested_resume_checkpoint_name,
                                    "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                                    "fallback_checkpoint_name": fallback_name,
                                    "compatibility": resume_workspace_compatibility,
                                },
                            )
                            _append_orchestration_event(
                                project_dir=control_state_of(orchestration_state),
                                session_id=session_id,
                                task_id=task_id,
                                event_type=EventType.RESUME_WORKSPACE_DRIFT,
                                details={
                                    "requested_checkpoint_name": requested_resume_checkpoint_name,
                                    "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                                    "fallback_checkpoint_name": fallback_name,
                                },
                            )
                            logger.warning(
                                "[ORCHESTRATION] Resume checkpoint drift detected for task %s; switched from %s to compatible fallback %s",
                                task_id,
                                resolved_resume_checkpoint_name,
                                fallback_name,
                            )
                            resolved_resume_checkpoint_name = fallback_name
                            resume_workspace_compatibility = fallback_compatibility
                            fallback_applied = True
                            break
                    if fallback_applied:
                        pass
                    else:
                        compatibility_error = (
                            "Checkpoint plan does not match the current workspace; "
                            "discarding saved execution state and replanning from existing files"
                        )
                        logger.warning(
                            "[ORCHESTRATION] %s task=%s checkpoint=%s details=%s",
                            compatibility_error,
                            task_id,
                            resolved_resume_checkpoint_name,
                            resume_workspace_compatibility,
                        )
                        emit_live(
                            "WARN",
                            "[ORCHESTRATION] Resume checkpoint plan no longer matches the current workspace; falling back to a fresh replan from existing files",
                            metadata={
                                "phase": "resume",
                                "reason": "resume_workspace_drift",
                                "requested_checkpoint_name": requested_resume_checkpoint_name,
                                "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                                "compatibility": resume_workspace_compatibility,
                            },
                        )
                        _append_orchestration_event(
                            project_dir=control_state_of(orchestration_state),
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.RESUME_WORKSPACE_DRIFT,
                            details={
                                "requested_checkpoint_name": requested_resume_checkpoint_name,
                                "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                                "compatibility": resume_workspace_compatibility,
                                "action": "replan",
                            },
                        )
                        _clear_resume_execution_state(compatibility_error)
                else:
                    compatibility_error = (
                        "Checkpoint plan does not match the current workspace; "
                        "honouring the requested checkpoint by discarding its saved execution state "
                        "and replanning from the current workspace"
                    )
                    logger.warning(
                        "[ORCHESTRATION] %s task=%s checkpoint=%s details=%s",
                        compatibility_error,
                        task_id,
                        resolved_resume_checkpoint_name,
                        resume_workspace_compatibility,
                    )
                    emit_live(
                        "WARN",
                        "[ORCHESTRATION] Requested resume checkpoint no longer matches the current workspace; "
                        "keeping the requested checkpoint context but starting a fresh replan",
                        metadata={
                            "phase": "resume",
                            "reason": "resume_workspace_drift",
                            "requested_checkpoint_name": requested_resume_checkpoint_name,
                            "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                            "compatibility": resume_workspace_compatibility,
                        },
                    )
                    _append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.RESUME_WORKSPACE_DRIFT,
                        details={
                            "requested_checkpoint_name": requested_resume_checkpoint_name,
                            "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                            "compatibility": resume_workspace_compatibility,
                            "action": "replan_requested_checkpoint",
                        },
                    )
                    _clear_resume_execution_state(compatibility_error)

            if orchestration_state.plan:
                try:
                    normalized_resume_plan = _normalize_plan_with_live_logging(
                        db,
                        session_id,
                        task_id,
                        orchestration_state.plan,
                        orchestration_state.project_dir,
                        logger,
                        session.instance_id,
                        "Checkpoint restore",
                    )
                    resume_plan_verdict = ValidatorService.validate_plan(
                        normalized_resume_plan,
                        output_text=json.dumps(normalized_resume_plan),
                        task_prompt=prompt,
                        execution_profile=execution_profile,
                        project_dir=orchestration_state.project_dir,
                        title=task.title if task else None,
                        description=task.description if task else None,
                        validation_severity=active_policy.validation_severity,
                        workflow_stage=getattr(task, "workflow_stage", None),
                        is_first_ordered_task=getattr(task, "plan_position", None) == 1,
                        planner_contract=planner_contract,
                        intent_mode=intent_mode,
                    )
                    orchestration_state.plan = normalized_resume_plan
                    _record_validation_verdict(
                        db,
                        session_id,
                        task_id,
                        orchestration_state,
                        resume_plan_verdict.verdict,
                    )
                    db.commit()
                    if not resume_plan_verdict.accepted:
                        resume_error = (
                            "Checkpoint plan failed validation on resume: "
                            + "; ".join(resume_plan_verdict.reasons[:3])
                        )
                        logger.warning(
                            "[ORCHESTRATION] %s Falling back to a fresh replan from the current workspace.",
                            resume_error,
                        )
                        emit_live(
                            "WARN",
                            "[ORCHESTRATION] Resume checkpoint plan failed validation; falling back to a fresh replan from the current workspace",
                            metadata={
                                "phase": "resume",
                                "reason": "invalid_resume_plan",
                                "validation_status": resume_plan_verdict.status,
                                "reasons": resume_plan_verdict.reasons[:10],
                            },
                        )
                        _clear_resume_execution_state(resume_error)
                except Exception:
                    # Resume never executes a checkpoint Plan whose
                    # normalization, validation, verdict recording or commit
                    # did not complete. Let the existing outer failure owner
                    # reconcile the terminal lifecycle with no retained Plan.
                    orchestration_state.plan = []
                    raise

            resumed_from_checkpoint = bool(orchestration_state.plan)
            if resumed_from_checkpoint:
                logger.info(
                    "[ORCHESTRATION] Resuming from checkpoint '%s' at step index %s",
                    resolved_resume_checkpoint_name,
                    orchestration_state.current_step_index,
                )
                emit_live(
                    "INFO",
                    f"[ORCHESTRATION] Resuming from checkpoint '{resolved_resume_checkpoint_name}' at step index {orchestration_state.current_step_index}",
                    metadata={
                        "phase": "resume",
                        "requested_checkpoint_name": requested_resume_checkpoint_name,
                        "resolved_checkpoint_name": resolved_resume_checkpoint_name,
                    },
                )

        refreshed_project_context = _build_base_project_context(
            task_service, project, task, hydration_result
        )
        workspace_review = task_service.review_existing_workspace(
            project=project,
            current_task=task,
            target_dir=orchestration_state.project_dir,
        )
        if workspace_review.get("has_existing_files"):
            refreshed_project_context = (
                f"{refreshed_project_context}\n"
                f"{workspace_review.get('summary', '')}"
            )[:7000]
            emit_live(
                "INFO",
                "[ORCHESTRATION] Reviewed existing task workspace before planning",
                metadata={
                    "phase": "workspace_review",
                    "file_count": workspace_review.get("file_count", 0),
                    "source_file_count": workspace_review.get("source_file_count", 0),
                    "placeholder_issue_count": workspace_review.get(
                        "placeholder_issue_count", 0
                    ),
                },
            )
        orchestration_state.project_context = refreshed_project_context
        validation_profile = ValidatorService.infer_validation_profile(
            prompt,
            execution_profile,
            title=task.title if task else None,
            description=task.description if task else None,
        )

        run_ctx = OrchestrationRunContext(
            db=db,
            session=session,
            project=project,
            task=task,
            session_task_link=session_task_link,
            session_id=session_id,
            task_id=task_id,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            execution_profile=execution_profile,
            validation_profile=validation_profile,
            runs_in_canonical_baseline=runs_in_canonical_baseline,
            orchestration_state=orchestration_state,
            runtime_service=runtime_service,
            task_service=task_service,
            logger=logger,
            emit_live=emit_live,
            error_handler=error_handler,
            policy_profile_name=active_policy.name,
            validation_severity=active_policy.validation_severity,
            completion_repair_budget=active_policy.completion_repair_budget,
            workflow_stage=getattr(task, "workflow_stage", None),
            task_execution_id=task_execution_id,
            claimed_session_instance_id=_claimed_session_instance_id,
            restore_workspace_snapshot_if_needed=restore_workspace_snapshot_if_needed,
            planning_backend=effective_guidance_planning_backend,
            execution_backend=_resolved_execution_backend,
            guidance_backend=guidance_backend,
            acceptance_task_prompt=acceptance_task_prompt,
            acceptance_authority_status=acceptance_authority_status,
            guidance_model_name=guidance_model_name,
            guidance_model_family=guidance_model_family,
            runtime_workspace_used=_runtime_sandbox is not None,
            intent_mode=intent_mode,
            planner_contract=planner_contract,
        )

        from app.services.orchestration.planning.planner_contract_registry import (
            compiled_plan_log_summary,
            planner_grounding_evidence,
        )

        emit_live(
            "INFO",
            "[ORCHESTRATION] Planner contract grounding propagated",
            metadata={
                "event_type": "planner_contract_grounding_propagated",
                "phase": "planning",
                "planner_grounding": planner_grounding_evidence(
                    planner_contract,
                    runtime_context={
                        "session_id": session_id,
                        "task_id": task_id,
                        "task_execution_id": task_execution_id,
                        "intent_mode": intent_mode,
                        "project_context_available": bool(
                            orchestration_state.project_context
                        ),
                        "execution_profile": execution_profile,
                        "workflow_stage": getattr(task, "workflow_stage", None),
                        "planning_backend": resolved_planning_backend,
                        "project_dir": str(orchestration_state.project_dir),
                    },
                ),
            },
        )

        gate_error = _run_virtual_merge_gate(
            db=db,
            project=project,
            current_task=task,
            execution_profile=execution_profile,
            get_state_manager_path_fn=_get_state_manager_read_path,
            profile_source=execution_profile_source,
        )
        if gate_error:
            admission_metadata = getattr(gate_error, "admission_metadata", {})
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = gate_error
            task_execution = get_task_execution(db, task_execution_id)
            mark_execution_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=task_execution,
                error_message=gate_error,
                completed_at=datetime.now(timezone.utc),
            )
            if task_execution is not None:
                update_execution_failure_metadata(
                    db,
                    task_execution.id,
                    failure_category="governance_hold",
                    backend_id=_resolved_execution_backend,
                )
            if admission_metadata:
                emit_live(
                    "ERROR",
                    "[ORCHESTRATION] Task admission held before planning",
                    metadata={
                        "phase": "admission",
                        "failure_category": "governance_hold",
                        **admission_metadata,
                    },
                )
                try:
                    _append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.TASK_ADMISSION_HELD,
                        details={
                            "failure_category": "governance_hold",
                            **admission_metadata,
                        },
                    )
                except Exception as exc:
                    logger.debug(
                        "[ORCHESTRATION] Failed to record task admission hold: %s",
                        exc,
                    )
            mark_session_paused(
                session,
                alert_level="error",
                alert_message=gate_error[:2000],
            )
            db.commit()
            restore_workspace_snapshot_if_needed("virtual merge gate failure")
            _write_project_state_snapshot(db, project, task, session_id)
            return {"status": "failed", "reason": "virtual_merge_gate_failed"}

        if (
            not resumed_from_checkpoint
            and task
            and task.steps
            and not orchestration_state.plan
        ):
            try:
                stored_plan_payload = json.loads(task.steps)
                stored_plan = _extract_plan_steps(stored_plan_payload)
                if stored_plan:
                    normalized_stored_plan = _normalize_plan_with_live_logging(
                        db,
                        session_id,
                        task_id,
                        stored_plan,
                        orchestration_state.project_dir,
                        logger,
                        session.instance_id,
                        "Stored task plan",
                    )
                    stored_plan_verdict = ValidatorService.validate_plan(
                        normalized_stored_plan,
                        output_text=json.dumps(normalized_stored_plan),
                        task_prompt=prompt,
                        execution_profile=execution_profile,
                        project_dir=orchestration_state.project_dir,
                        title=task.title if task else None,
                        description=task.description if task else None,
                        validation_severity=active_policy.validation_severity,
                        workflow_stage=getattr(task, "workflow_stage", None),
                        is_first_ordered_task=getattr(task, "plan_position", None) == 1,
                        planner_contract=planner_contract,
                        intent_mode=intent_mode,
                    )
                    orchestration_state.plan = normalized_stored_plan
                    _record_validation_verdict(
                        db,
                        session_id,
                        task_id,
                        orchestration_state,
                        stored_plan_verdict.verdict,
                    )
                    db.commit()
                    if not stored_plan_verdict.accepted:
                        logger.warning(
                            "[ORCHESTRATION] Stored plan for task %s failed validation: %s",
                            task_id,
                            "; ".join(stored_plan_verdict.reasons[:3]),
                        )
                        emit_live(
                            "WARN",
                            "[ORCHESTRATION] Saved plan failed validation; discarding and replanning",
                            metadata={
                                "phase": "planning",
                                "source": "stored_task_plan",
                                "validation_status": stored_plan_verdict.status,
                                "reasons": stored_plan_verdict.reasons[:10],
                            },
                        )
                        orchestration_state.plan = []
                        task.steps = None
                        db.commit()
                    else:
                        logger.info(
                            "[ORCHESTRATION] Reusing stored plan for task %s with %s steps",
                            task_id,
                            len(orchestration_state.plan),
                        )
                        emit_live(
                            "INFO",
                            f"[ORCHESTRATION] Reusing saved plan with {len(orchestration_state.plan)} steps",
                            metadata={
                                "phase": "planning",
                                "source": "stored_task_plan",
                            },
                        )
            except Exception as stored_plan_error:
                # A stored Plan is only an execution input after normalization,
                # verdict recording and commit all complete. Never let a
                # partially admitted in-memory Plan bypass the existing
                # pre-acceptance planning owner.
                orchestration_state.plan = []
                logger.warning(
                    "[ORCHESTRATION] Failed to reuse stored plan for task %s: %s",
                    task_id,
                    stored_plan_error,
                )

        if not resumed_from_checkpoint and not orchestration_state.plan:
            # P48-ARCH-02: no Discovery or Planning request when the Task
            # needs generated-code execution this deployment cannot provide.
            _refuse_without_generated_code_execution(
                execution_profile, emit_live=emit_live
            )
            _inject_progress_notes_into_context(
                orchestration_state=orchestration_state,
                logger=logger,
            )
            if settings.PSS_CONTINUATION_INJECTION_ENABLED and project:
                from app.services.project.state_summary import (
                    _inject_project_state_summary_into_context,
                )

                _inject_project_state_summary_into_context(
                    orchestration_state=orchestration_state,
                    db=db,
                    project_id=project.id,
                    logger=logger,
                    task_position=getattr(task, "plan_position", None),
                    include_artifacts=not settings.ARTIFACT_CONTINUATION_ENABLED,
                )
            if settings.ARTIFACT_CONTINUATION_ENABLED and project:
                from app.services.project.state_summary import (
                    _inject_project_artifacts_into_context,
                )

                _inject_project_artifacts_into_context(
                    orchestration_state=orchestration_state,
                    db=db,
                    project_id=project.id,
                    logger=logger,
                    task_position=getattr(task, "plan_position", None),
                )
            if settings.WORKING_MEMORY_INJECTION_ENABLED:
                from app.services.orchestration.working_memory import (
                    inject_working_memory_into_context,
                )

                # P1f: check per-project/session injection activation (non-fatal)
                _inject_ok = True
                if project:
                    try:
                        from app.services.human_guidance.activation import (
                            check_activation_flag as _check_act,
                        )

                        _inject_ok = _check_act(
                            db,
                            project_id=getattr(project, "id", None),
                            session_id=session_id,
                            flag="injection_enabled",
                        )
                    except Exception:
                        pass

                if _inject_ok:
                    inject_working_memory_into_context(
                        orchestration_state=orchestration_state,
                        task=task,
                        logger=logger,
                    )
                else:
                    logger.info(
                        "[HG_RUNTIME_PATH] wm_injection=off (activation disabled"
                        " for project=%s session=%s)",
                        getattr(project, "id", None),
                        session_id,
                    )
            if settings.REPO_MEMORY_INJECTION_ENABLED:
                from app.services.orchestration.repo_memory import (
                    inject_repo_memory_into_context,
                )

                inject_repo_memory_into_context(
                    orchestration_state=orchestration_state,
                    logger=logger,
                )
            # HG-P1c-2: guidance conflict detection (warning-only, non-blocking).
            if project and task:
                from app.services.human_guidance.conflicts import (
                    run_conflict_detection_if_enabled,
                )

                run_conflict_detection_if_enabled(
                    db=db,
                    project_id=project.id,
                    session_id=session_id,
                    task_id=task_id,
                    user_id=getattr(project, "user_id", None),
                    task_title=getattr(task, "title", "") or "",
                    task_description=getattr(task, "description", "") or "",
                    backend=run_ctx.guidance_backend,
                    model_family=run_ctx.guidance_model_family,
                )
            active_failure_phase = "planning"
            with start_langfuse_observation(
                name="planning-phase",
                as_type="span",
                input={
                    "prompt_chars": len(prompt or ""),
                    "project_context_chars": len(
                        orchestration_state.project_context or ""
                    ),
                },
                metadata={
                    "session_id": session_id,
                    "task_id": task_id,
                    "execution_profile": execution_profile,
                    "phase": "planning",
                },
            ) as planning_phase_observation:
                # HG-P2c: emit backend/HG coverage diagnostic before planning.
                try:
                    from app.services.orchestration.phases.planning_guidance_enforcement import (
                        emit_hg_p2b_worker_coverage as _emit_hg_coverage,
                    )
                    from app.config import settings as _cfg

                    _emit_hg_coverage(
                        execution_backend=_resolved_execution_backend,
                        resolved_planning_backend=resolved_planning_backend,
                        use_configured_planning_runtime=use_configured_planning_runtime,
                        hg_table_enabled=_cfg.HUMAN_GUIDANCE_TABLE_ENABLED,
                        logger=logger,
                    )
                except Exception:
                    pass  # diagnostic only — never block planning

                original_runtime_service = run_ctx.runtime_service
                if planning_runtime_service is not None:
                    run_ctx.runtime_service = planning_runtime_service
                try:
                    planning_phase_result = _execute_planning_phase(
                        ctx=run_ctx,
                        workspace_review=workspace_review,
                        extract_structured_text=_extract_structured_text,
                        extract_plan_steps=_extract_plan_steps,
                        looks_like_truncated_multistep_plan=_looks_like_truncated_multistep_plan,
                        normalize_plan_with_live_logging=_normalize_plan_with_live_logging,
                        workspace_violation_error_cls=TaskWorkspaceViolationError,
                    )
                finally:
                    run_ctx.runtime_service = original_runtime_service
                update_langfuse_observation(
                    planning_phase_observation,
                    output=planning_phase_result,
                    metadata={
                        "phase": "planning",
                        "plan_steps": len(orchestration_state.plan or []),
                    },
                    level=(
                        "ERROR"
                        if planning_phase_result.get("status") == "failed"
                        else None
                    ),
                    status_message=(
                        str(planning_phase_result.get("reason") or "")[:500] or None
                    ),
                )
                if planning_backend_override:
                    escalation_result_metadata = {
                        "event_type": EventType.LANE_ESCALATION_RESULT,
                        "phase": "planning",
                        "planning_backend_override": planning_backend_override,
                        "planning_runtime": planning_runtime_metadata,
                        "validation_result": planning_phase_result.get("status"),
                        "result_reason": planning_phase_result.get("reason"),
                        "plan_steps": len(orchestration_state.plan or []),
                        **(planning_escalation_metadata or {}),
                    }
                    emit_live(
                        "INFO",
                        "[ORCHESTRATION] Stronger planning lane returned to the normal acceptance gate",
                        metadata=escalation_result_metadata,
                    )
                    try:
                        _append_orchestration_event(
                            project_dir=control_state_of(orchestration_state),
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.LANE_ESCALATION_RESULT,
                            details=escalation_result_metadata,
                        )
                    except Exception as exc:
                        logger.debug(
                            "[ORCHESTRATION] Failed to record lane escalation result: %s",
                            exc,
                        )
                    if session is not None:
                        session.escalation_backend_id = None
                        db.add(session)
                        db.commit()
            terminal_grounding = planner_grounding_evidence(
                planner_contract,
                runtime_context={
                    "session_id": session_id,
                    "task_id": task_id,
                    "task_execution_id": task_execution_id,
                    "stage": "planner_terminal",
                    "execution_profile": execution_profile,
                    "workflow_stage": getattr(task, "workflow_stage", None),
                    "planning_backend": resolved_planning_backend,
                    "project_dir": str(orchestration_state.project_dir),
                },
            )
            last_plan_validation = (
                orchestration_state.last_plan_validation
                if isinstance(orchestration_state.last_plan_validation, dict)
                else {}
            )
            terminal_evidence = {
                "event_type": "planner_terminal_evidence",
                "phase": "planning",
                "planner_grounding": terminal_grounding,
                "planner_terminal_reason": planning_phase_result.get("reason"),
                "planner_status": planning_phase_result.get("status"),
                "selected_planning_path": (
                    (last_plan_validation.get("details") or {})
                    .get("task1_bootstrap_contract", {})
                    .get("selected_planning_path")
                ),
                "rejected_alternatives": (
                    (last_plan_validation.get("details") or {})
                    .get("task1_bootstrap_contract", {})
                    .get("rejected_alternatives", [])
                ),
                "compiled_plan_summary": compiled_plan_log_summary(
                    orchestration_state.plan
                ),
                "execution_start_reached": planning_phase_result.get("status")
                == "completed",
            }
            emit_live(
                "INFO" if terminal_evidence["execution_start_reached"] else "WARN",
                "[ORCHESTRATION] Planner terminal evidence retained",
                metadata=terminal_evidence,
            )
            if planning_phase_result.get("status") != "completed":
                if planning_phase_result.get("terminal_failure") and (
                    planning_phase_result.get("failure_category")
                    == "discovery_terminal_failure"
                ):
                    # Phase 36 ER4: the bounded discovery stage persisted the
                    # terminal *attempt* evidence only -- it does not own the
                    # Session outcome.  Commit the attempt failure metadata,
                    # then hand the terminal result to the existing outer
                    # worker failure boundary so FailureCoordinator performs
                    # the canonical lifecycle reconciliation exactly once.
                    # Returning here used to leave the Session running with no
                    # continuation and no live owner (CA2).
                    if task_execution_id is not None:
                        update_execution_failure_metadata(
                            db,
                            task_execution_id,
                            failure_category="discovery_terminal_failure",
                            backend_id=_resolved_execution_backend,
                        )
                        db.commit()
                    raise terminal_attempt_handoff_from_planning_result(
                        planning_phase_result,
                        session_id=session_id,
                        task_execution_id=task_execution_id,
                        expected_session_instance_id=_claimed_session_instance_id,
                    )
                planning_failure = RuntimeError(
                    str(planning_phase_result.get("reason") or "planning_failed")
                )
                if planning_phase_result.get("failure_category") == (
                    "resource_exhaustion"
                ):
                    planning_failure.failure_category = "resource_exhaustion"
                if getattr(run_ctx, "planning_repair_response_completed", False):
                    planning_failure.runtime_diagnostics = {
                        "planning_repair_response_completed": True,
                        "retry_fence": "completed_semantic_repair_response",
                        "failure_phase": "planning",
                    }
                raise planning_failure

        _save_orchestration_checkpoint(
            db, session_id, task_id, prompt, orchestration_state
        )

        emit_live(
            "INFO",
            "[ORCHESTRATION] Planner execution start reached",
            metadata={
                "event_type": "planner_execution_start",
                "phase": "execution",
                "planner_grounding": planner_grounding_evidence(
                    planner_contract,
                    runtime_context={
                        "session_id": session_id,
                        "task_id": task_id,
                        "task_execution_id": task_execution_id,
                        "stage": "execution_start",
                        "execution_profile": execution_profile,
                        "workflow_stage": getattr(task, "workflow_stage", None),
                        "planning_backend": resolved_planning_backend,
                        "project_dir": str(orchestration_state.project_dir),
                    },
                ),
                "compiled_plan_summary": compiled_plan_log_summary(
                    orchestration_state.plan
                ),
            },
        )

        with start_langfuse_observation(
            name="execution-phase",
            as_type="span",
            input={
                "planned_steps": len(orchestration_state.plan or []),
                "current_step_index": orchestration_state.current_step_index,
            },
            metadata={
                "session_id": session_id,
                "task_id": task_id,
                "execution_profile": execution_profile,
                "phase": "executing",
            },
        ) as execution_phase_observation:
            active_failure_phase = "execution"
            step_loop_result = _execute_step_loop(
                ctx=run_ctx,
                extract_structured_text=_extract_structured_text,
                normalize_step=_normalize_step,
                normalize_plan_with_live_logging=_normalize_plan_with_live_logging,
                workspace_violation_error_cls=TaskWorkspaceViolationError,
                write_project_state_snapshot_fn=_write_project_state_snapshot,
                record_live_log_fn=_record_live_log,
            )
            update_langfuse_observation(
                execution_phase_observation,
                output=step_loop_result,
                metadata={
                    "phase": "executing",
                    "completed_steps": len(
                        getattr(orchestration_state, "completed_steps", []) or []
                    ),
                },
                level=("ERROR" if step_loop_result.get("status") == "failed" else None),
                status_message=str(step_loop_result.get("reason") or "")[:500] or None,
            )
        if step_loop_result.get("status") == "completed":
            with start_langfuse_observation(
                name="task-summary-phase",
                as_type="span",
                input={
                    "completed_steps": len(
                        getattr(orchestration_state, "completed_steps", []) or []
                    ),
                    "execution_results": len(
                        orchestration_state.execution_results or []
                    ),
                },
                metadata={
                    "session_id": session_id,
                    "task_id": task_id,
                    "phase": "task_summary",
                    "execution_profile": execution_profile,
                },
            ) as task_summary_observation:
                step_loop_result = _CompletionCoordinator().complete_task(
                    ctx=run_ctx,
                    write_project_state_snapshot_fn=_write_project_state_snapshot,
                    get_next_pending_project_task_fn=_get_next_pending_project_task,
                    get_latest_session_task_link_fn=_get_latest_session_task_link,
                    execute_orchestration_task_delay_fn=execute_orchestration_task.delay,
                    build_task_report_payload_fn=_build_task_report_payload,
                    render_task_report_fn=_render_task_report,
                )
                update_langfuse_observation(
                    task_summary_observation,
                    output=step_loop_result,
                    metadata={"phase": "task_summary"},
                    level=(
                        "ERROR" if step_loop_result.get("status") == "failed" else None
                    ),
                    status_message=str(step_loop_result.get("reason") or "")[:500]
                    or None,
                )
        update_langfuse_observation(
            trace_observation,
            output=step_loop_result,
            level="ERROR" if step_loop_result.get("status") == "failed" else None,
            status_message=str(step_loop_result.get("reason") or "")[:500] or None,
        )
        if step_loop_result.get("status") == "failed":
            _emit_task1_product_event(
                "task1_execution_failed",
                reason=str(step_loop_result.get("reason") or "task_failed"),
                level="WARN",
            )
            failure_reason = str(step_loop_result.get("reason") or "task_failed")
            failure_category = step_loop_result.get(
                "failure_category"
            ) or classify_failure(
                failure_reason,
                _resolved_execution_backend,
                {
                    "failure_phase": "execution",
                    "failure_category": step_loop_result.get("failure_category"),
                },
            )
            if task_execution_id is not None:
                update_execution_failure_metadata(
                    db,
                    task_execution_id,
                    failure_category=failure_category,
                    backend_id=_resolved_execution_backend,
                )
            try:
                emit_live(
                    "ERROR",
                    "[ORCHESTRATION] Task terminal failure classified",
                    metadata={
                        "phase": "failure",
                        "failure_category": failure_category,
                        "terminal_cause": failure_category,
                        "operator_pause_requested": False,
                    },
                )
            except Exception:
                pass
            if failure_reason == TerminalReason.VERIFICATION_FAILED:
                if is_e3_continuation_dispatch:
                    finalize_logical_failure(
                        db,
                        session,
                        task_execution=task_execution,
                        failure_reason=failure_reason,
                    )
                else:
                    mark_session_failed(
                        session,
                        failed_at=datetime.now(timezone.utc),
                        alert_level="error",
                        alert_message=failure_reason[:2000],
                    )
            else:
                if is_e3_continuation_dispatch:
                    revoke_autonomous_continuation(
                        db,
                        session,
                        resulting_status="paused",
                        reason=failure_reason[:2000],
                    )
                else:
                    mark_session_paused(
                        session,
                        alert_level="error",
                        alert_message=failure_reason[:2000],
                    )
            db.commit()
            # Session availability is independent of this attempt's terminal
            # workflow. The budget owner enforces quiescence for any active
            # child and makes repeated closure idempotent.
            close_task_workflow(
                db, task_execution_id, reason="returned_terminal_failure"
            )
        elif step_loop_result.get("status") == "completed":
            _emit_task1_product_event(
                "task1_execution_succeeded",
                reason=str(step_loop_result.get("reason") or "completed"),
            )
        return step_loop_result

    except TaskCompletionRejected as exc:
        completion_rejected = True
        db.rollback()
        logger.info(
            "[ORCHESTRATION] Rejected stale task completion for task %s: %s",
            task_id,
            exc.reason,
        )
        update_langfuse_observation(
            trace_observation,
            output={"status": "rejected", "reason": exc.reason},
            metadata={"completion_rejected": True},
            status_message=exc.reason,
        )
        return {"status": "rejected", "reason": exc.reason}
    except Exception as exc:
        from celery.exceptions import Retry as _CeleryRetry

        if invocation_reference_token is None:
            try:
                if project is None and session is not None and session.project_id:
                    project = (
                        db.query(Project)
                        .filter(Project.id == session.project_id)
                        .first()
                    )
                if project is not None and project.workspace_path:
                    interrupted_project_dir = project_control_state_location(
                        Path(
                            resolve_project_workspace_path(
                                project.workspace_path, project.name
                            )
                        ),
                        project.id,
                        db=db,
                    )
                    _incomplete_projection, invocation_reference_token = (
                        _start_task_invocation_provenance(
                            celery_task=self,
                            project_id=project.id,
                            session_id=session_id,
                            task_id=task_id,
                            task_execution_id=task_execution_id,
                            project_dir=interrupted_project_dir,
                            invocation_started_at=invocation_started_at,
                        )
                    )
            except Exception:
                # Initialization provenance is optional. It remains absent
                # rather than affecting the execution's original failure.
                pass
        if isinstance(exc, _CeleryRetry):
            raise
        if capacity_retry_scheduled and session is not None:
            # The E4 marker is committed before ``self.retry``.  A broker or
            # Celery publication failure therefore must not fall through to
            # FailureCoordinator, whose ordinary exception writer could
            # overwrite the still-recoverable capacity wait.
            try:
                db.rollback()
                current_session = (
                    db.query(SessionModel).filter(SessionModel.id == session_id).first()
                )
                if current_session is not None:
                    db.add(
                        LogEntry(
                            session_id=session_id,
                            session_instance_id=current_session.instance_id,
                            task_id=task_id,
                            task_execution_id=task_execution_id,
                            level="ERROR",
                            message=(
                                "E4 backend capacity publication failed after "
                                "retry_pending commit"
                            ),
                            log_metadata=json.dumps(
                                {
                                    "dispatch_kind": "e4_backend_capacity",
                                    "backend_id": _resolved_execution_backend,
                                    "continuation_task_id": continuation_task_id
                                    or task_id,
                                    "continuation_kind": "backend_capacity",
                                    "continuation_retry_count": getattr(
                                        current_session,
                                        "continuation_retry_count",
                                        None,
                                    ),
                                    "task_execution_id": task_execution_id,
                                    "error": str(exc),
                                }
                            ),
                        )
                    )
                    db.commit()
            except Exception:
                db.rollback()
            logger.error(
                "[E4] Backend capacity publication failed after durable retry "
                "intent for session %s task %s: %s",
                session_id,
                task_id,
                exc,
            )
            return {
                "status": "ignored",
                "reason": "backend_capacity_publication_failed",
            }
        if (
            is_e3_continuation_dispatch
            and not continuation_claimed
            and session is not None
        ):
            # A continuation delivery is already represented durably by its
            # retry_pending marker.  Provider/bootstrap/claim-storage errors
            # before the strict claim must not enter the generic attempt
            # failure writer, which could turn a still-recoverable delivery
            # into a false logical terminal.  Retain the committed marker for
            # reconciliation and make the infrastructure failure inspectable.
            try:
                db.rollback()
                current_session = (
                    db.query(SessionModel).filter(SessionModel.id == session_id).first()
                )
                if current_session is not None:
                    db.add(
                        LogEntry(
                            session_id=session_id,
                            session_instance_id=current_session.instance_id,
                            task_id=task_id,
                            task_execution_id=task_execution_id,
                            level="ERROR",
                            message="E3 continuation failed before strict claim",
                            log_metadata=json.dumps(
                                {
                                    "dispatch_kind": "e3_continuation",
                                    "continuation_task_id": continuation_task_id,
                                    "continuation_kind": continuation_kind,
                                    "continuation_retry_count": continuation_retry_count,
                                    "task_execution_id": task_execution_id,
                                    "error": str(exc),
                                }
                            ),
                        )
                    )
                    db.commit()
            except Exception:
                db.rollback()
            logger.error(
                "[E3] Continuation delivery failed before strict claim for session %s task %s: %s",
                session_id,
                task_id,
                exc,
            )
            return {
                "status": "ignored",
                "reason": (
                    "managed_capacity_acquisition_uncertain"
                    if capacity_acquisition_uncertain
                    else "continuation_claim_not_completed"
                ),
            }
        try:
            _fail_cat = classify_failure(
                str(exc),
                _resolved_execution_backend,
                {
                    **(
                        getattr(exc, "runtime_diagnostics", None)
                        if isinstance(getattr(exc, "runtime_diagnostics", None), dict)
                        else {}
                    ),
                    "failure_phase": resolve_failure_phase(
                        str(exc), active_failure_phase
                    ),
                    "failure_category": getattr(exc, "failure_category", None),
                    "exception_type": type(exc).__name__,
                    "provider_failure_classification": getattr(
                        exc, "provider_failure_classification", None
                    ),
                },
            )
            if task_execution_id is not None:
                update_execution_failure_metadata(
                    db,
                    task_execution_id,
                    failure_category=_fail_cat,
                    backend_id=_resolved_execution_backend,
                )
            if _fail_cat == "backend_timeout":
                try:
                    emit_live(
                        "ERROR",
                        "[ORCHESTRATION] Backend timeout reached before backend completion; timeout remains authoritative",
                        metadata={
                            "phase": "execution_timeout",
                            "reason": "backend_timeout",
                            "backend_id": _resolved_execution_backend,
                            "failure_category": "backend_timeout",
                            "terminal_reason": "timeout_before_backend_completion",
                        },
                    )
                except Exception:
                    pass
        except Exception:
            pass
        update_langfuse_observation(
            trace_observation,
            output={"status": "failed", "reason": "exception"},
            metadata={"exception_type": exc.__class__.__name__},
            level="ERROR",
            status_message=str(exc)[:500],
        )
        _FailureCoordinator().handle_failure(
            self_task=self,
            ctx=(
                run_ctx
                if run_ctx is not None
                else (
                    OrchestrationRunContext(
                        db=db,
                        session=session,
                        project=project,
                        task=task,
                        session_task_link=session_task_link,
                        session_id=session_id,
                        task_id=task_id,
                        prompt=prompt,
                        timeout_seconds=timeout_seconds,
                        execution_profile=execution_profile,
                        validation_profile=validation_profile,
                        runs_in_canonical_baseline=runs_in_canonical_baseline,
                        orchestration_state=orchestration_state,
                        runtime_service=None,
                        task_service=None,
                        logger=logger,
                        emit_live=lambda *_args, **_kwargs: None,
                        error_handler=error_handler,
                        policy_profile_name=(
                            active_policy.name
                            if active_policy is not None
                            else "balanced"
                        ),
                        validation_severity=(
                            active_policy.validation_severity
                            if active_policy is not None
                            else "standard"
                        ),
                        completion_repair_budget=(
                            active_policy.completion_repair_budget
                            if active_policy is not None
                            else 1
                        ),
                        workflow_stage=getattr(task, "workflow_stage", None),
                        task_execution_id=task_execution_id,
                        restore_workspace_snapshot_if_needed=restore_workspace_snapshot_if_needed,
                        runtime_workspace_used=_runtime_sandbox is not None,
                        intent_mode=normalize_task_intent(
                            getattr(task, "intent_mode", None)
                        ),
                        acceptance_task_prompt=acceptance_task_prompt,
                        acceptance_authority_status=acceptance_authority_status,
                    )
                    if session and task
                    else None
                )
            ),
            exc=exc,
            get_latest_session_task_link_fn=_get_latest_session_task_link,
            queue_task_for_session_fn=_queue_task_for_session,
            failure_phase=active_failure_phase,
        )

    finally:
        # Phase 23D-3: this dispatch is completing on its own (not via a
        # forced SIGTERM) -- unregister the forced-termination cleanup
        # closure so it never fires after this point.
        _unregister_forced_termination_cleanup()
        # Release the canonical-root lock before any other terminal cleanup.
        # A sandbox/backend cleanup failure must not strand a failed run's
        # mutation lock. Token-guarded __exit__ preserves replacement owners.
        if project_mutation_lock_context is not None:
            try:
                project_mutation_lock_context.__exit__(None, None, None)
            except Exception as lock_exc:
                logger.warning(
                    "[ORCHESTRATION] Failed to release project mutation lock: %s",
                    lock_exc,
                )
            project_mutation_lock_context = None
        try:
            if planning_backend_override and session is not None:
                session.escalation_backend_id = None
                db.add(session)
            if (
                not completion_rejected
                and project
                and task
                and task_execution_id
                and orchestration_state
            ):
                task_service_for_change_set = TaskService(db)
                _change_set_snapshot_key = _workspace_snapshot_key(
                    task_id, task_execution_id
                )
                # Phase 23D-8 (Finding 3): a Runtime Workspace sandbox was
                # required for this dispatch (RUNTIME_WORKSPACE_ENABLED and a
                # canonical-baseline run) but was never allocated -- e.g. the
                # execution failed before `maybe_allocate_runtime_workspace`
                # returned. `orchestration_state.project_dir` still points at
                # the live Project Workspace in this case (Model A fallback
                # in RuntimeExecutorContext), and no pre-run snapshot was ever
                # captured there for this execution. Never diff/copy from the
                # live Project Workspace in this state -- fail closed instead.
                #
                # Phase 23D-10: this must commit immediately, not batch with
                # the commit below. `_sync_task_execution_from_task_state`
                # (below) can leave task_execution.status FAILED (set by
                # FailureCoordinator.mark_task_attempt_failed) while
                # task/session_task_link are reset to PENDING for a retry
                # (FailureCoordinator's retry branch calls
                # mark_task_attempt_pending without task_execution=), which
                # trips its own status-mismatch guard and returns without a
                # commit -- silently dropping this row on `db.close()` and
                # regressing GET /tasks/{id}/change-set to "not_recorded".
                # The durable operator signal must land before any
                # subsequent retry/checkpoint bookkeeping, committed or not.
                captured_change_set = None
                if (
                    runs_in_canonical_baseline
                    and settings.RUNTIME_WORKSPACE_ENABLED
                    and _runtime_sandbox is None
                ):
                    task_service_for_change_set.record_task_execution_change_set_unavailable(
                        project,
                        task,
                        session_id=session_id,
                        task_execution_id=task_execution_id,
                        snapshot_key=_change_set_snapshot_key,
                        reason="runtime_not_allocated",
                        commit=True,
                    )
                else:
                    existing_change_set = (
                        task_service_for_change_set.get_task_execution_change_set(
                            task_execution_id=task_execution_id
                        )
                    )
                    existing_change_set_payload = existing_change_set or {}
                    existing_review_decision = (
                        existing_change_set_payload.get("review_decision") or {}
                    )
                    preserve_canonical_acceptance_candidate = (
                        existing_change_set_payload.get("changed_count", 0) > 0
                        and existing_review_decision.get("reason")
                        == "canonical_change_set_requires_independent_acceptance"
                    )
                    if preserve_canonical_acceptance_candidate:
                        # Completion may have restored a direct canonical-root
                        # candidate after persisting its artifact for
                        # independent acceptance. Never overwrite that durable
                        # non-empty Change Set by diffing the restored baseline.
                        logger.info(
                            "[ORCHESTRATION] Preserving non-empty Change Set for "
                            "task_execution_id=%s during terminal sync",
                            task_execution_id,
                        )
                        captured_change_set = existing_change_set_payload
                    else:
                        captured_change_set = task_service_for_change_set.persist_task_execution_change_set(
                            project,
                            task,
                            session_id=session_id,
                            task_execution_id=task_execution_id,
                            snapshot_key=_change_set_snapshot_key,
                            target_dir=Path(orchestration_state.project_dir),
                            preserve_project_root_rules=runs_in_canonical_baseline,
                            status=getattr(
                                getattr(task, "status", None), "value", None
                            ),
                            commit=False,
                            # Terminal re-capture keeps the coordinator's final
                            # Review projection for the same candidate (FPS).
                            preserve_review_decision=True,
                        )
                recovery_record = (
                    (locals().get("step_loop_result") or {}).get(
                        "verification_environment_recovery"
                    )
                    if isinstance(locals().get("step_loop_result"), dict)
                    else None
                )
                if (
                    isinstance(captured_change_set, dict)
                    and int(captured_change_set.get("changed_count") or 0) > 0
                    and isinstance(recovery_record, dict)
                ):
                    review_decision = task_service_for_change_set.verification_environment_review_decision(
                        captured_change_set.get("review_decision"),
                        captured_change_set,
                        recovery_record,
                    )
                    if review_decision is not None:
                        task_service_for_change_set.update_task_execution_change_set_review_decision(
                            task_execution_id=task_execution_id,
                            review_decision=review_decision,
                            commit=False,
                        )
                        db.commit()
            if not completion_rejected:
                _sync_task_execution_from_task_state(
                    db,
                    task_execution_id,
                    task=task,
                    session_task_link=session_task_link,
                )
        except Exception as sync_exc:
            logger.warning(
                "[ORCHESTRATION] Failed to sync task execution %s: %s",
                task_execution_id,
                sync_exc,
            )
        if (
            _backend_slot_acquired
            and _backend_slot_redis is not None
            and _backend_slot_backend_id
        ):
            try:
                _release_backend_slot_safely(
                    _backend_slot_redis,
                    _backend_slot_backend_id,
                    session_id=session_id,
                    task_execution_id=task_execution_id,
                    expected_owner_evidence=_backend_slot_owner_evidence,
                )
            except Exception as _rel_exc:
                logger.warning(
                    "[ORCHESTRATION] Failed to release backend slot for backend=%s "
                    "session_id=%s task_execution_id=%s: %s",
                    _backend_slot_backend_id,
                    session_id,
                    task_execution_id,
                    _rel_exc,
                )
        for _bound_runtime_service in (runtime_service, planning_runtime_service):
            if _bound_runtime_service is None or not hasattr(
                _bound_runtime_service, "release_runtime_workspace_binding"
            ):
                continue
            # Phase 23D: discard the ephemeral executor workspace binding (if
            # any was established) on every terminal path, mirroring the
            # sandbox disposal below. Never raises.
            try:
                _bound_runtime_service.release_runtime_workspace_binding()
            except Exception:
                if invocation_reference_token is not None:
                    _reset_invocation_reference(invocation_reference_token)
                    invocation_reference_token = None
                raise
        if _runtime_sandbox is not None:
            # Phase 23C (Goal 5): dispose the Task Execution Sandbox on every
            # terminal path -- success, failure, cancellation, timeout, or
            # exception all reach this `finally`. No promotion of sandbox
            # content back to the Project Workspace happens here or anywhere
            # else in this phase; disposal is unconditional and never raises.
            _disposed_path = _runtime_sandbox.path
            _dispose_runtime_workspace_safely(
                _runtime_sandbox,
                project_root=_runtime_sandbox_project_root,
                logger_obj=logger,
            )
            logger.info(
                "[ORCHESTRATION] Disposed Runtime Workspace %s for task %s "
                "(task_execution_id=%s)",
                _disposed_path,
                task_id,
                task_execution_id,
            )
            if _runtime_sandbox_project_root is not None:
                try:
                    _append_orchestration_event(
                        project_dir=project_control_state_location(
                            _runtime_sandbox_project_root,
                            project.id if project else None,
                            db=db,
                        ),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.RUNTIME_WORKSPACE_DISPOSED,
                        details={
                            "runtime_workspace": str(_disposed_path),
                            "project_workspace": str(_runtime_sandbox_project_root),
                        },
                    )
                except Exception:
                    pass
        if invocation_reference_token is not None:
            _reset_invocation_reference(invocation_reference_token)
            invocation_reference_token = None
        if trace_context_manager is not None:
            trace_context_manager.__exit__(None, None, None)
        flush_langfuse()
        db.close()


# Backward-compatible alias for older imports and serialized task references.
execute_openclaw_task = execute_orchestration_task

# Maintenance tasks re-exported for backward compatibility with older imports.
from app.tasks.maintenance import (  # noqa: E402
    cleanup_old_logs,
    generate_task_report,
    process_github_webhook,
    scheduled_task_execution,
    sweep_orphaned_running_sessions,
)

__all__ = [
    "answer_human_intervention_query",
    "cleanup_old_logs",
    "execute_openclaw_task",
    "execute_orchestration_task",
    "receive_execution_task_dispatch",
    "generate_task_report",
    "process_github_webhook",
    "scheduled_task_execution",
    "sweep_orphaned_running_sessions",
]


@celery_app.task(bind=True, max_retries=1, default_retry_delay=5)
def answer_human_intervention_query(
    self, intervention_id: int, session_id: int
) -> None:
    """Ask the AI to respond to an operator query submitted via 'Request Review'.

    Stores the AI's response in InterventionRequest.context_snapshot and emits
    live logs so the frontend shows progress: one "thinking" log immediately,
    then the answer when the LLM call completes.
    """
    from app.models import InterventionRequest
    from app.services.agents.agent_runtime import invoke_runtime_prompt

    db = get_db_session()
    try:
        session = get_session_or_404(db, session_id)
        req = (
            db.query(InterventionRequest)
            .filter(InterventionRequest.id == intervention_id)
            .first()
        )
        if not req or req.status != "pending":
            return

        project = db.query(Project).filter(Project.id == req.project_id).first()
        project_name = project.name if project else f"project-{req.project_id}"
        historical_execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.session_id == session_id,
                TaskExecution.task_id == req.task_id,
            )
            .order_by(TaskExecution.id.desc())
            .first()
        )

        human_question = req.prompt or ""

        # Emit immediately so the frontend shows "AI is working" rather than a
        # silent spinner for the full duration of the LLM call.
        _record_live_log(
            db,
            session_id,
            req.task_id,
            "INFO",
            "[OPERATOR-QUERY] Processing operator question…",
            session_instance_id=session.instance_id,
            metadata={
                "phase": "human_intervention",
                "intervention_id": intervention_id,
                "status": "processing",
                "human_question": human_question,
            },
        )
        db.commit()

        ai_prompt = (
            f"An operator has submitted a question mid-session. "
            f"Project: {project_name}. "
            f"Operator question: {human_question}\n\n"
            f"Answer concisely and helpfully. If you need workspace context to answer, "
            f"say so and describe what you would need. Do NOT execute any commands."
        )

        result = invoke_runtime_prompt(
            db,
            ai_prompt,
            session_id=session_id,
            task_id=req.task_id,
            timeout_seconds=90,
            session_prefix="human_intervention",
            role=BackendRole.EXECUTION,
            backend_override=(
                historical_execution.backend_id if historical_execution else None
            ),
        )
        ai_answer = str((result or {}).get("output", "")).strip() or "(No response)"

        # Store AI answer in context_snapshot as JSON while preserving non-object snapshots.
        existing = _decode_context_snapshot_object(req.context_snapshot)
        existing["ai_response"] = ai_answer
        req.context_snapshot = json.dumps(existing)
        db.commit()

        # Emit the completed answer so WebSocket picks it up
        _record_live_log(
            db,
            session_id,
            req.task_id,
            "INFO",
            f"[OPERATOR-QUERY] AI response to operator question: {ai_answer[:500]}",
            session_instance_id=session.instance_id,
            metadata={
                "phase": "human_intervention",
                "intervention_id": intervention_id,
                "status": "answered",
                "ai_response": ai_answer,
                "human_question": human_question,
            },
        )
        db.commit()
        logger.info(
            "AI answered operator intervention %s for session %s",
            intervention_id,
            session_id,
        )
    except Exception as exc:
        logger.error("answer_human_intervention_query failed: %s", exc)
        db.rollback()
        try:
            req = (
                db.query(InterventionRequest)
                .filter(InterventionRequest.id == intervention_id)
                .first()
            )
            if req and req.status == "pending":
                snapshot = _decode_context_snapshot_object(req.context_snapshot)
                snapshot["ai_response_error"] = str(exc)
                req.context_snapshot = json.dumps(snapshot)
                req.status = "failed"
                _record_live_log(
                    db,
                    session_id,
                    req.task_id,
                    "ERROR",
                    "[OPERATOR-QUERY] AI response failed; operator action is required.",
                    metadata={
                        "phase": "human_intervention",
                        "intervention_id": intervention_id,
                        "status": "failed",
                    },
                )
                db.commit()
        except Exception as persistence_exc:
            db.rollback()
            logger.error(
                "Failed to persist intervention failure for %s: %s",
                intervention_id,
                persistence_exc,
            )
    finally:
        db.close()


@celery_app.task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    queue=settings.CELERY_QUEUE_NAME,
)
def receive_execution_task_dispatch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Receive one Phase 29C-4 dispatch and acquire runtime ownership.

    This phase stops immediately after the durable ownership and lifecycle
    start transaction.  It never invokes a provider or creates a workspace.
    Late acknowledgement plus ``reject_on_worker_lost`` means a process death
    before commit can be redelivered; a delivery after commit replays the same
    fenced ownership row.
    """

    from app.services.execution import (
        execution_task_runtime_ownership_service as ownership_module,
    )

    ownership_service = getattr(
        ownership_module, "Execution" + "TaskRuntimeOwnershipService"
    )
    ownership_error = ownership_module.ExecutionRuntimeOwnershipError

    db = get_db_session()
    try:
        request = getattr(self, "request", None)
        broker_task_id = getattr(request, "id", "") or str(
            payload.get("broker_task_id", "")
        )
        worker_instance_id, worker_hostname, process_start_identity, worker_pid = (
            _runtime_worker_identity()
        )
        result = ownership_service(db).receive_worker_dispatch(
            payload,
            broker_task_id,
            worker_id=getattr(request, "hostname", None) or worker_instance_id,
            worker_hostname=worker_hostname,
            worker_pid=worker_pid,
            worker_process_start_identity=process_start_identity,
            worker_instance_id=worker_instance_id,
        )
        db.commit()
        return {
            "status": (
                "RUNTIME_OWNERSHIP_REPLAYED"
                if result.replayed
                else "RUNTIME_OWNERSHIP_ACQUIRED"
            ),
            "dispatch_intent_id": result.lease.dispatch_intent_id,
            "runtime_attempt_id": result.lease.execution_task_attempt_id,
            "execution_task_id": result.lease.execution_task_id,
            "broker_task_id": result.lease.broker_task_id,
            "runtime_lease_id": result.lease.id,
            "ownership_fencing_token": result.lease.ownership_fencing_token,
            "lifecycle_transition_sequence": result.transition.sequence,
        }
    except ownership_error as exc:
        db.rollback()
        return {"status": "rejected", "error_code": exc.code}
    except Exception:
        db.rollback()
        logger.exception("Phase 29C-5 worker receipt failed")
        return {
            "status": "rejected",
            "error_code": "runtime_ownership_integrity_failure",
        }
    finally:
        db.close()
