"""Phase 31C-R3: failure-family convergence regressions.

Family A — execution coordination: canonical-root promotion under the
already-held dispatch lock, and single-authority retry/recovery ownership.
Family B — planner contract integrity: artifact-task bootstrap
classification and intact rejected-plan repair excerpts.
Family C — completion validation: covered in
test_phase10l_verification_integrity.py (pre-existing-source waiver).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.agents.agent_runtime import RuntimeCapabilityError
from app.services.orchestration.coordinators.failure_coordinator import (
    FailureCoordinator,
)
from app.services.orchestration.diagnostics.outcome_observability import (
    build_failure_evidence,
    persist_failure_evidence,
)
from app.services.orchestration.recovery.failure_classifier import FailureClassifier
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from app.services.orchestration.state.persistence import record_live_log
from app.services.orchestration.lifecycle.transitions import schedule_continuation
from app.services.orchestration.planning.repair_prompts import (
    PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS,
    PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS,
    compact_invalid_output_excerpt,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    BootstrapTaskType,
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.types import OrchestrationRunContext
from app.services.session.execution_policy import (
    classify_failure,
    is_retry_exempt_category,
    resolve_failure_phase,
    should_retry,
)
from app.services.workspace.baseline_promotion_service import (
    BaselinePromotionService,
)
from app.services.workspace.project_mutation_lock import ProjectMutationLockError

_LOG = logging.getLogger(__name__)


def _NOOP(*a, **k):
    return None


class _TerminalSelfTask:
    max_retries = 0

    class request:
        retries = 0

    def retry(self, exc, **kwargs):
        raise AssertionError("celery retry should not be called")


class _RetryCapableSelfTask(_TerminalSelfTask):
    max_retries = 3

    def __init__(self):
        self.retry_calls = 0

    def retry(self, exc, **kwargs):
        self.retry_calls += 1
        raise AssertionError("retry-exempt planning failure was retried")


# ---------------------------------------------------------------------------
# Family A — canonical-root promotion under an already-held dispatch lock
# ---------------------------------------------------------------------------


def _promotion_service_double():
    calls = {"run_locked": 0, "unlocked": 0, "context": 0}

    class _Mutations:
        def run_locked(self, project, *, project_root, operation, owner, fn):
            calls["run_locked"] += 1
            return fn()

    double = SimpleNamespace(
        get_project_root=lambda project: Path("/tmp/r3-project"),
        canonical_mutations=_Mutations(),
    )

    def _unlocked(project, task, change_set):
        calls["unlocked"] += 1
        return {"files_copied": 1}

    double.promote_change_set_into_baseline_unlocked = _unlocked
    double._trigger_engineering_context_generation = lambda project: calls.__setitem__(
        "context", calls["context"] + 1
    )
    return double, calls


def test_promote_change_set_lock_already_held_skips_reacquisition():
    double, calls = _promotion_service_double()
    result = BaselinePromotionService.promote_change_set_into_baseline(
        double,
        SimpleNamespace(id=1),
        SimpleNamespace(id=2),
        {"task_execution_id": 3},
        lock_already_held=True,
    )
    assert result == {"files_copied": 1}
    assert calls["run_locked"] == 0
    assert calls["unlocked"] == 1
    assert calls["context"] == 1


def test_promote_change_set_default_path_still_acquires_lock():
    double, calls = _promotion_service_double()
    result = BaselinePromotionService.promote_change_set_into_baseline(
        double,
        SimpleNamespace(id=1),
        SimpleNamespace(id=2),
        {"task_execution_id": 3},
    )
    assert result == {"files_copied": 1}
    assert calls["run_locked"] == 1
    assert calls["unlocked"] == 1


# ---------------------------------------------------------------------------
# Family A — retry ownership: classification of deterministic capability
# rejections and auto-recovery gating
# ---------------------------------------------------------------------------


def test_context_window_rejection_is_retry_exempt():
    category = classify_failure(
        "OpenClaw CLI error: FailoverError: Model context window too small "
        "(8192 tokens). Minimum is 16000.",
        "local_openclaw",
        {},
    )
    assert category == "backend_transport_error"
    assert is_retry_exempt_category(category) is True


def test_blocked_model_rejection_is_retry_exempt():
    category = classify_failure(
        "[agent] blocked model (context window too small): ollama/x ctx=8192",
        "local_openclaw",
        {},
    )
    assert category == "backend_transport_error"
    assert is_retry_exempt_category(category) is True


def test_generic_execution_failure_stays_retry_eligible():
    category = classify_failure("step 2 raised AssertionError", "b", {})
    assert category == "execution_failure"
    assert is_retry_exempt_category(category) is False


def test_untyped_planning_exception_is_not_automatically_retried(db_session):
    ctx, _session, _task = _seed_auto_ctx(db_session)
    reason = (
        "FileNotFoundError: [Errno 2] No such file or directory: "
        "'/tmp/project/tests/test_wordcount.py'"
    )

    failure_phase = resolve_failure_phase(reason, "planning")
    assert failure_phase == "planning"
    assert resolve_failure_phase("planning verifier failed", "execution") == "execution"

    category = classify_failure(
        reason,
        "local_openclaw",
        {
            "failure_phase": failure_phase,
            "exception_type": "FileNotFoundError",
        },
    )

    assert category == "planning_source_missing"
    assert is_retry_exempt_category(category) is True
    assert should_retry(db_session, ctx.task_execution_id, category) is False


def _seed_auto_ctx(db_session):
    project = Project(name="R3 Project", workspace_path="/tmp/r3-auto")
    db_session.add(project)
    db_session.flush()
    session = SessionModel(
        project_id=project.id,
        name="R3 Session",
        status="running",
        execution_mode="automatic",
        is_active=True,
    )
    task = Task(
        project_id=project.id,
        title="R3 Task",
        status=TaskStatus.RUNNING,
        task_subfolder="task-r3",
        plan_position=1,
    )
    db_session.add_all([session, task])
    db_session.flush()
    link = SessionTask(
        session_id=session.id, task_id=task.id, status=TaskStatus.RUNNING
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    db_session.add_all([link, execution])
    db_session.commit()
    ctx = OrchestrationRunContext(
        db=db_session,
        session=session,
        project=project,
        task=task,
        session_task_link=link,
        session_id=session.id,
        task_id=task.id,
        prompt="test prompt",
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="implementation",
        runs_in_canonical_baseline=False,
        orchestration_state=None,
        runtime_service=None,
        task_service=None,
        logger=_LOG,
        emit_live=_NOOP,
        error_handler=type(
            "EH", (), {"should_retry": staticmethod(lambda exc, ctx: False)}
        )(),
        restore_workspace_snapshot_if_needed=None,
        task_execution_id=execution.id,
    )
    return ctx, session, task


def _run_handle_failure(ctx, exc, queue_fn, *, failure_phase=None, self_task=None):
    return FailureCoordinator().handle_failure(
        self_task=self_task or _TerminalSelfTask(),
        ctx=ctx,
        exc=exc,
        get_latest_session_task_link_fn=lambda *a, **k: None,
        write_project_state_snapshot_fn=_NOOP,
        save_orchestration_checkpoint_fn=_NOOP,
        record_live_log_fn=_NOOP,
        queue_task_for_session_fn=queue_fn,
        failure_phase=failure_phase,
    )


def test_mutation_lock_conflict_does_not_queue_automatic_recovery(db_session):
    ctx, session, task = _seed_auto_ctx(db_session)
    queue_fn = MagicMock()
    exc = ProjectMutationLockError(
        project_id=ctx.project.id,
        operation="execute_canonical_root_task",
        lock_path=Path("/tmp/r3-auto/.agent/locks/x.mutation.lock"),
    )

    with pytest.raises(ProjectMutationLockError):
        _run_handle_failure(ctx, exc, queue_fn)

    queue_fn.assert_not_called()
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED


def test_retry_exempt_capability_failure_does_not_queue_automatic_recovery(
    db_session,
):
    ctx, session, task = _seed_auto_ctx(db_session)
    queue_fn = MagicMock()
    exc = RuntimeError(
        "OpenClaw request failed: FailoverError: Model context window too "
        "small (8192 tokens). Minimum is 16000."
    )

    with pytest.raises(RuntimeError):
        _run_handle_failure(ctx, exc, queue_fn)

    queue_fn.assert_not_called()
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED


def test_structured_provider_context_code_overrides_capacity_text_and_is_durable(
    db_session,
):
    exc = RuntimeCapabilityError(
        "Runtime role 'execution' has no verified effective context capacity; "
        "at least 16000 tokens are required.",
        code="provider_context_insufficient",
    )
    category = classify_failure(
        str(exc),
        "direct_ollama",
        {
            "exception_type": type(exc).__name__,
            "runtime_error_code": exc.code,
        },
    )
    assert category == "backend_configuration_invalid"
    assert category != "backend_capacity_limit"
    assert is_retry_exempt_category(category)
    failure_event = FailureClassifier.classify(exc)
    assert failure_event.failure_class == "backend_configuration_invalid"
    reflection = MagicMock()
    decision = RecoveryStrategyRegistry.route(
        failure_event,
        llm_callable=reflection,
    )
    assert decision.strategy == "terminal"
    reflection.assert_not_called()

    evidence = build_failure_evidence(
        exc=exc,
        session_id=1,
        task_id=1,
        task_execution_id=1,
        orchestration_phase="failure",
        task_status_before_failure="pending",
        session_task_status_before_failure=None,
        task_execution_status_before_failure="pending",
        orchestration_status_before_failure=None,
        failure_category=category,
        failure_class="unknown_failure",
        retry_capacity=False,
        automatic_recovery_eligible=False,
        project_mutation_lock_classification=False,
        planning_lock_classification=False,
        timeout_classification=False,
        authoritative_success_recorded=False,
    )
    assert evidence["exception_code"] == "provider_context_insufficient"
    assert "16000 tokens" in evidence["exception_message"]

    ctx, session, task = _seed_auto_ctx(db_session)
    persist_failure_evidence(
        evidence=evidence,
        project_dir=None,
        session_id=session.id,
        task_id=task.id,
        task_execution_id=ctx.task_execution_id,
        session_instance_id=session.instance_id,
        append_orchestration_event_fn=MagicMock(),
        record_live_log_fn=record_live_log,
        db=db_session,
        logger=_LOG,
    )
    persisted = (
        db_session.query(LogEntry)
        .filter(
            LogEntry.task_execution_id == ctx.task_execution_id,
            LogEntry.message
            == "[ORCHESTRATION] Failure evidence captured before recovery/terminal handling",
        )
        .one()
    )
    assert json.loads(persisted.log_metadata)["exception_code"] == (
        "provider_context_insufficient"
    )


def test_unstructured_backend_capacity_text_keeps_capacity_classification():
    assert (
        classify_failure("backend at capacity", "direct_ollama", {})
        == "backend_capacity_limit"
    )


def test_structured_capability_failure_skips_celery_and_auto_recovery(db_session):
    ctx, _session, task = _seed_auto_ctx(db_session)
    ctx.error_handler = SimpleNamespace(should_retry=lambda *_args: True)
    queue_fn = MagicMock()
    celery_task = _RetryCapableSelfTask()
    exc = RuntimeCapabilityError(
        "Runtime role 'execution' has no verified effective context capacity; "
        "at least 16000 tokens are required.",
        code="provider_context_insufficient",
    )

    with pytest.raises(RuntimeCapabilityError):
        _run_handle_failure(ctx, exc, queue_fn, self_task=celery_task)

    assert celery_task.retry_calls == 0
    queue_fn.assert_not_called()
    execution = db_session.get(TaskExecution, ctx.task_execution_id)
    assert execution.failure_category == "backend_configuration_invalid"


def test_generic_execution_failure_still_queues_one_automatic_recovery(db_session):
    ctx, session, task = _seed_auto_ctx(db_session)

    def queue_fn(*, db, session, task_id, **kwargs):
        execution = TaskExecution(
            session_id=session.id,
            task_id=task_id,
            attempt_number=(
                db.query(TaskExecution)
                .filter(
                    TaskExecution.session_id == session.id,
                    TaskExecution.task_id == task_id,
                )
                .count()
                + 1
            ),
            status=TaskStatus.PENDING,
        )
        db.add(execution)
        db.flush()
        schedule_continuation(
            db,
            session,
            task_execution=execution,
            continuation_task_id=task_id,
            continuation_kind=kwargs["continuation_kind"],
            retry_count=kwargs["continuation_retry_count"],
        )
        return {"task_id": task_id, "task_execution_id": execution.id}

    exc = RuntimeError("step 2 raised AssertionError in generated code")

    result = _run_handle_failure(ctx, exc, queue_fn)

    assert result is None
    db_session.refresh(session)
    assert session.status == "retry_pending"


def test_planning_exception_skips_celery_retry_and_automatic_recovery(db_session):
    ctx, _session, task = _seed_auto_ctx(db_session)
    ctx.error_handler = SimpleNamespace(should_retry=lambda *_args: True)
    queue_fn = MagicMock()
    celery_task = _RetryCapableSelfTask()
    exc = FileNotFoundError(
        2, "No such file or directory", "/tmp/project/tests/test_wordcount.py"
    )

    with pytest.raises(FileNotFoundError):
        _run_handle_failure(
            ctx,
            exc,
            queue_fn,
            failure_phase="planning",
            self_task=celery_task,
        )

    assert celery_task.retry_calls == 0
    queue_fn.assert_not_called()
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED
    execution = (
        db_session.query(TaskExecution)
        .filter(TaskExecution.id == ctx.task_execution_id)
        .one()
    )
    assert execution.status == TaskStatus.FAILED
    assert execution.failure_category == "planning_source_missing"


def test_unsupported_backend_skips_celery_retry_and_automatic_recovery(db_session):
    from app.services.agents.agent_backends import UnsupportedAgentBackendError

    ctx, _session, task = _seed_auto_ctx(db_session)
    ctx.error_handler = SimpleNamespace(should_retry=lambda *_args: True)
    queue_fn = MagicMock()
    celery_task = _RetryCapableSelfTask()
    exc = UnsupportedAgentBackendError("Unsupported orchestration backend: missing")

    with pytest.raises(UnsupportedAgentBackendError):
        _run_handle_failure(ctx, exc, queue_fn, self_task=celery_task)

    assert celery_task.retry_calls == 0
    queue_fn.assert_not_called()
    db_session.refresh(task)
    assert task.status == TaskStatus.FAILED
    execution = (
        db_session.query(TaskExecution)
        .filter(TaskExecution.id == ctx.task_execution_id)
        .one()
    )
    assert execution.status == TaskStatus.FAILED
    assert execution.failure_category == "backend_configuration_invalid"


def test_transient_backend_transport_error_keeps_celery_retry(db_session):
    ctx, _session, _task = _seed_auto_ctx(db_session)
    ctx.error_handler = SimpleNamespace(should_retry=lambda *_args: True)
    celery_task = _RetryCapableSelfTask()
    exc = RuntimeError("provider transport reset by peer")

    # The double raises from retry(); only the publication attempt matters.
    try:
        _run_handle_failure(ctx, exc, MagicMock(), self_task=celery_task)
    except Exception:
        pass

    assert celery_task.retry_calls == 1


# ---------------------------------------------------------------------------
# Family B — bootstrap classification of artifact-only tasks with bare
# action-verb prompts
# ---------------------------------------------------------------------------

_S16_PROMPT = (
    "Implement the requested review-held change: add a short 'Review "
    "checklist' section to README-PILOT.md describing that a human must "
    "verify the Stage 1 evidence before publication. Prepare the change set "
    "and leave it for human review; do not publish or modify unrelated files."
)

_README_PLAN = [
    {
        "step_number": 1,
        "description": "Add the Review checklist section",
        "commands": [],
        "verification": (
            "python -c \"import sys; c=open('README-PILOT.md').read(); "
            "sys.exit(0 if 'Review checklist' in c else 1)\""
        ),
        "rollback": None,
        "expected_files": ["README-PILOT.md"],
        "ops": [
            {
                "op": "write_file",
                "path": "README-PILOT.md",
                "content": (
                    "# Overview\n\n## Review checklist\n\n"
                    "A human must verify the Stage 1 evidence before "
                    "publication.\n"
                ),
            }
        ],
    }
]


def test_action_verb_artifact_task_classifies_artifact_only():
    verdict = validate_task1_bootstrap_contract(
        plan=_README_PLAN,
        task_prompt=_S16_PROMPT,
    )
    assert verdict.contract.bootstrap_task_type == BootstrapTaskType.ARTIFACT_ONLY
    assert verdict.passed, verdict.violations


def test_source_noun_prompt_still_forces_mixed_on_artifact_plan():
    verdict = validate_task1_bootstrap_contract(
        plan=_README_PLAN,
        task_prompt=(
            "Implement the parser module in app/parser.py and summarize the "
            "behavior in README-PILOT.md."
        ),
    )
    assert verdict.contract.bootstrap_task_type == BootstrapTaskType.MIXED
    assert not verdict.passed
    assert "task1_bootstrap_missing_expected_source_files" in verdict.violation_codes


def test_source_intent_without_artifact_vocabulary_still_requires_source():
    verdict = validate_task1_bootstrap_contract(
        plan=[
            {
                "step_number": 1,
                "description": "Write notes",
                "commands": [],
                "verification": "python -c \"print('ok')\"",
                "rollback": None,
                "expected_files": ["notes.txt"],
                "ops": [{"op": "write_file", "path": "notes.txt", "content": "x" * 40}],
            }
        ],
        task_prompt="Implement the new validation behavior for uploads.",
    )
    # No artifact vocabulary and no source surface: stays UNKNOWN, which keeps
    # source materialization required — the lazy-plan guard is preserved.
    assert verdict.contract.bootstrap_task_type == BootstrapTaskType.UNKNOWN
    assert not verdict.passed
    assert "task1_bootstrap_missing_expected_source_files" in verdict.violation_codes


# ---------------------------------------------------------------------------
# Family B — intact rejected plans are passed whole to the repair pass
# ---------------------------------------------------------------------------


def _plan_json_of_length(target_chars: int) -> str:
    steps = []
    index = 1
    while True:
        steps.append(
            {
                "step_number": index,
                "description": "step " + "d" * 120,
                "commands": ["python -c \"print('x')\""],
                "verification": "python3 -m pytest -q",
                "rollback": None,
                "expected_files": ["app/main.py"],
            }
        )
        text = json.dumps(steps)
        if len(text) >= target_chars:
            return text
        index += 1


def test_intact_json_plan_is_not_truncated_in_repair_excerpt():
    plan_text = _plan_json_of_length(2200)
    assert len(plan_text) > PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS
    assert len(plan_text) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    excerpt = compact_invalid_output_excerpt(plan_text)
    assert "...<truncated malformed planning output>..." not in excerpt
    assert json.loads(excerpt) == json.loads(plan_text)


def test_oversized_json_plan_still_truncates():
    # P44-CORE-03 (D2): an oversized parseable Plan is no longer cut by
    # character offset; it is summarized within the existing intact-Plan bound.
    plan_text = _plan_json_of_length(PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS + 500)
    excerpt = compact_invalid_output_excerpt(plan_text)
    assert excerpt != plan_text
    assert excerpt.startswith("[REJECTED PLAN SUMMARY:")
    assert len(excerpt) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS


def test_non_plan_json_over_limit_still_truncates():
    text = "prose " * 300
    excerpt = compact_invalid_output_excerpt(text)
    assert "...<truncated malformed planning output>..." in excerpt
