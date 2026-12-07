"""P46C-01-C3: Planning circuit breaker accounting, admission and retry.

Every history below is produced by the product: canonical Task API dispatch,
production Worker, Planning, Validator, structured execution, pytest
verification and FailureCoordinator.  Only provider responses are scripted and
the Celery retry publish is recorded instead of delivered.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from celery.exceptions import Retry
from celery.result import allow_join_result
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_current_active_user, get_current_user
from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
    User,
)
from app.services.orchestration.phases.planning_support import (
    MAX_PLANNING_RETRIES,
    _count_prior_failed_planning_executions,
)
from app.services.orchestration.types import ValidationVerdict
from app.services.orchestration.validation.validator import ValidatorService
from app.tasks import worker
from app.tests.test_p41_product_03_maintenance_e2e import (
    CORRECT_FIX,
    EXISTING_TEST,
    SLUG_SOURCE,
    TASK_DESCRIPTION,
    WRONG_FIX,
    _git,
    _maintenance_plan,
    _MaintenanceProviderAdapter,
)

REFUSED = "planning_circuit_breaker_opened_persisted_attempts"


class _Provider(_MaintenanceProviderAdapter):
    """One scripted behaviour per attempt; every request is recorded."""

    def __init__(self, plan: list[dict[str, Any]], mode: str, calls: list) -> None:
        super().__init__(plan)
        self.mode = mode
        self.calls = calls

    async def execute_task(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        result = await super().execute_task(prompt, **kwargs)
        if self.calls[-1]["kind"] != "planner_or_execution_reasoning":
            return result
        if self.mode == "no_plan":
            return {"status": "completed", "output": json.dumps([])}
        if self.mode == "transport":
            error = RuntimeError("provider request failed: connection reset")
            error.runtime_diagnostics = {"completion_status": "transport_failed"}
            raise error
        return result


class _Product:
    """One disposable Project/Task/Session driven through the product route."""

    def __init__(self, api_app, db_factory, workspace_root, monkeypatch) -> None:
        for setting, value in (
            ("INLINE_PLANNING", True),
            ("PLANNING_BACKEND", "openai_chat_completions"),
            ("EXECUTION_BACKEND", "openai_chat_completions"),
            ("PLANNER_MODEL", "qwen-local"),
            ("EXECUTION_MODEL", "qwen-local"),
            ("AGENT_MODEL", "qwen-local"),
            ("PLANNING_ADAPTATION_PROFILE", "ollama_default"),
            ("EXECUTION_ADAPTATION_PROFILE", "ollama_default"),
            ("EXECUTION_CONTEXT_TOKENS", 64_000),
            ("DEBUG_REPAIR_CONTEXT_TOKENS", 64_000),
            ("PLANNING_REPAIR_ENABLED", False),
            ("RUNTIME_WORKSPACE_ENABLED", True),
            ("DEMO_MODE", False),
        ):
            monkeypatch.setattr(settings, setting, value)
        self.monkeypatch = monkeypatch
        self.db = db_factory()
        self.workspace = workspace_root / "p46c01-c3-textkit"
        for relative, content in (
            ("textkit/__init__.py", ""),
            ("textkit/slug.py", SLUG_SOURCE),
            ("tests/test_slug.py", EXISTING_TEST),
        ):
            path = self.workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        _git(self.workspace, "init", "-q")
        _git(self.workspace, "add", ".")
        identity = ("-c", "user.email=c3@example.invalid", "-c", "user.name=C3")
        _git(self.workspace, *identity, "commit", "-qm", "baseline")

        project = Project(
            name="C3 textkit", workspace_path=str(self.workspace), user_id=1
        )
        self.db.add(project)
        self.db.flush()
        task = Task(
            project_id=project.id,
            title="Fix slugify edge hyphens",
            description=TASK_DESCRIPTION,
            status=TaskStatus.PENDING,
            plan_position=1,
            template_id="dependency-config-change",
        )
        self.db.add(task)
        self.db.commit()
        self.task_id = task.id

        user = User(id=1, email="eval@local.dev", hashed_password="x", is_active=True)
        api_app.dependency_overrides[get_current_user] = lambda: user
        api_app.dependency_overrides[get_current_active_user] = lambda: user
        self.client = TestClient(api_app)

        self.mode, self.plan = "plan", _maintenance_plan(CORRECT_FIX)
        self.calls: list[dict[str, Any]] = []
        self.retries: list[dict[str, Any]] = []
        real_task = worker.execute_orchestration_task
        monkeypatch.setattr(
            worker,
            "create_agent_runtime",
            lambda *a, **k: _Provider(self.plan, self.mode, self.calls),
        )
        monkeypatch.setattr(worker, "get_db_session", db_factory)

        def retry(*_args: Any, **kwargs: Any):
            self.retries.append(kwargs)
            raise Retry("recorded", kwargs.get("exc"), kwargs.get("countdown"))

        monkeypatch.setattr(real_task, "retry", retry)

        # The broker delivers after the dispatch transaction, never inside it.
        self.real_task = real_task
        self.published: list[tuple[str, dict[str, Any]]] = []

        def publish(*, kwargs: dict[str, Any], task_id: str | None = None, **_o: Any):
            celery_id = task_id or f"c3-{uuid.uuid4()}"
            self.published.append((celery_id, kwargs))
            return SimpleNamespace(id=celery_id)

        monkeypatch.setattr(
            worker,
            "execute_orchestration_task",
            SimpleNamespace(
                delay=lambda **kwargs: publish(kwargs=kwargs), apply_async=publish
            ),
        )

    def deliver(self) -> None:
        celery_id, kwargs = self.published.pop()
        assert not self.published
        applied = self.real_task.apply(kwargs=kwargs, task_id=celery_id)
        with allow_join_result():
            applied.get(propagate=False, disable_sync_subtasks=False)

    def attempt(self, mode: str = "plan", *, fix: str = CORRECT_FIX, **body: Any):
        """Dispatch once through the public API and return the attempt's facts."""

        self.mode, self.plan = mode, _maintenance_plan(fix)
        calls, retries = len(self.calls), len(self.retries)
        response = self.client.post(f"/api/v1/tasks/{self.task_id}/execute", json=body)
        assert response.status_code == 202, response.text
        self.deliver()
        self.db.expire_all()
        execution = self.db.get(TaskExecution, response.json()["task_execution_id"])
        return SimpleNamespace(
            id=execution.id,
            session_id=execution.session_id,
            status=execution.status,
            category=execution.failure_category,
            calls=[call["kind"] for call in self.calls[calls:]],
            retries=self.retries[retries:],
            metadata=self.metadata(execution.id),
        )

    def metadata(self, execution_id: int) -> list[dict[str, Any]]:
        rows = (
            self.db.query(LogEntry)
            .filter(LogEntry.task_execution_id == execution_id)
            .order_by(LogEntry.id)
        )
        return [json.loads(row.log_metadata or "{}") for row in rows]

    def count(self, session_id: int, before: int | None = None) -> int:
        self.db.expire_all()
        return _count_prior_failed_planning_executions(
            SimpleNamespace(
                db=self.db,
                task_id=self.task_id,
                session_id=session_id,
                task_execution_id=before,
            )
        )

    def candidate_rejected(self):
        """TE 412 shape: accepted Plan, passing pytest, rejected candidate."""

        with self.monkeypatch.context() as patch:
            patch.setattr(
                ValidatorService,
                "validate_task_completion",
                staticmethod(
                    lambda **_k: ValidationVerdict(
                        stage="task_completion",
                        status="rejected",
                        profile="mutation",
                        reasons=["candidate check could not be started"],
                        details={},
                    )
                ),
            )
            return self.attempt()


@pytest.fixture
def product(api_app, db_session_factory, isolated_workspace_root, monkeypatch):
    harness = _Product(
        api_app, db_session_factory, isolated_workspace_root, monkeypatch
    )
    yield harness
    harness.client.close()
    harness.db.close()


def _reached_execution(attempt) -> bool:
    return any(
        row.get("event_type") == "planner_execution_start" for row in attempt.metadata
    )


def _refused(attempt) -> bool:
    return any(row.get("reason") == REFUSED for row in attempt.metadata)


def test_downstream_failures_do_not_open_the_planning_breaker(product):
    """TEs 411-414: one Planning failure, two failures after accepted Plans."""

    planning = product.attempt("no_plan")
    candidate = product.candidate_rejected()
    verification = product.attempt(fix=WRONG_FIX)
    for attempt, reached in (
        (planning, False),
        (candidate, True),
        (verification, True),
    ):
        assert attempt.status == TaskStatus.FAILED
        assert _reached_execution(attempt) is reached
    assert planning.session_id == candidate.session_id == verification.session_id

    # The same Plan the rejected candidate attempt already accepted.
    final = product.attempt()

    assert not _refused(final)
    assert product.count(planning.session_id, final.id) == 1
    assert _reached_execution(final)
    assert final.status == TaskStatus.DONE


def test_open_breaker_is_refused_before_any_provider_request(product):
    for _ in range(MAX_PLANNING_RETRIES):
        attempt = product.attempt("no_plan")
        assert attempt.status == TaskStatus.FAILED
        # Admitted: each spent its Planning request.  (C6: the third ends at the
        # breaker instead of sending a repair that could not be used.)
        assert "planner_or_execution_reasoning" in attempt.calls

    refused = product.attempt()

    assert _refused(refused)
    assert refused.calls == []
    assert refused.retries == []
    assert refused.status == TaskStatus.FAILED
    assert product.count(refused.session_id, refused.id) == MAX_PLANNING_RETRIES
    session = product.db.get(SessionModel, refused.session_id)
    assert session.status not in {"running", "recovering", "retry_pending"}

    # A refusal is not itself a Planning failure, and the circuit stays open.
    again = product.attempt()
    assert _refused(again) and again.calls == [] and again.retries == []
    assert product.count(again.session_id) == MAX_PLANNING_RETRIES


def test_two_planning_failures_leave_the_breaker_closed(product):
    for expected in (1, 2):
        attempt = product.attempt("no_plan")
        assert product.count(attempt.session_id) == expected

    third = product.attempt()

    assert not _refused(third)
    assert third.status == TaskStatus.DONE


def test_transient_provider_failure_keeps_its_automatic_retry(product):
    attempt = product.attempt("transport")

    assert attempt.calls
    assert not _refused(attempt)
    assert len(attempt.retries) == 1


def test_cancelled_planning_attempt_does_not_count(product):
    """TEs 409/410: an operator or monitor stop is not a Planning failure."""

    attempt = product.attempt("no_plan")
    assert product.count(attempt.session_id) == 1
    execution = product.db.get(TaskExecution, attempt.id)
    execution.status = TaskStatus.CANCELLED
    execution.failure_category = "manual_stop"
    product.db.commit()

    assert product.count(attempt.session_id) == 0


def test_count_is_isolated_by_task_and_session(product):
    attempt = product.attempt("no_plan")
    first = product.db.get(SessionModel, attempt.session_id)
    other = SessionModel(project_id=first.project_id, name="other", status="pending")
    sibling = Task(project_id=first.project_id, title="other", description="other")
    product.db.add_all([other, sibling])
    product.db.commit()

    assert product.count(first.id) == 1
    assert product.count(other.id) == 0
    product.task_id = sibling.id
    assert product.count(first.id) == 0


PLANNING_START = {
    "phase": "planning",
    "planner_grounding": {"runtime_planner_context": {"stage": "planning_phase_start"}},
}
EXECUTION_START = {"phase": "planning", "event_type": "planner_execution_start"}


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([], 1),
        ([{"phase": "planning"}], 1),
        ([{"phase": "planning", "planner_grounding": "malformed"}], 1),
        ([{"phase": ["malformed"]}, PLANNING_START], 1),
        ([{"phase": "workspace_restore"}], 0),
        ([PLANNING_START, EXECUTION_START], 0),
        # One TaskExecution rerun by Celery counts once, by its last outcome.
        ([PLANNING_START, PLANNING_START], 1),
        ([PLANNING_START, EXECUTION_START, PLANNING_START], 1),
        ([PLANNING_START, {"reason": REFUSED, "consecutive_failures": 0}], 0),
        # Failures of this run that open the breaker are Planning failures.
        ([PLANNING_START, {"reason": REFUSED, "consecutive_failures": 1}], 1),
    ],
)
def test_persisted_evidence_interpretation(product, records, expected):
    project_id = product.db.get(Task, product.task_id).project_id
    session = SessionModel(project_id=project_id, name="legacy", status="failed")
    product.db.add(session)
    product.db.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=product.task_id,
        attempt_number=1,
        status=TaskStatus.FAILED,
    )
    product.db.add(execution)
    product.db.flush()
    for record in records:
        product.db.add(
            LogEntry(
                session_id=session.id,
                task_id=product.task_id,
                task_execution_id=execution.id,
                level="INFO",
                message="evidence",
                log_metadata=json.dumps(record),
            )
        )
        product.db.flush()
    product.db.commit()

    assert product.count(session.id) == expected
