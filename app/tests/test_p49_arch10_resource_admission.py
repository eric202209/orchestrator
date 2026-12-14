"""Provider-free integration checks for the Phase 49 resource seam."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.config import settings
from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.models import (
    Base,
    PlanningSession,
    Project,
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.planning.providers.base import (
    PlanningArtifactKind,
    PlanningRequest,
    PlanningRuntimeOptions,
    ReasoningControls,
    SamplingControls,
)
from app.services.planning.providers.direct_openai_compatible import (
    DirectOpenAICompatiblePlanningProvider,
)
from app.services.agents.providers.ollama_adapter import OllamaRuntime
from app.services.agents.providers.openai_adapter import OpenAIResponsesRuntime
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.execution import workflow_lifecycle as wl
from app.services.execution import workflow_budget as wb
from app.services.execution.workflow_lifecycle import planning_identity_scope
from app.services.execution.workflow_budget import ReservationStatus
from app.tests.test_phase40e4r3a_workflow_budget import _engine, _raw, _session


MIGRATION_059 = next(m for m in MIGRATIONS if m.version == wb.MIGRATION_VERSION)


class _Response:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, body):
        self._body = body
        self.content = json.dumps(body).encode()

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _AsyncClient:
    calls: list[dict] = []
    failure: BaseException | None = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, "kwargs": kwargs, "client": self.kwargs})
        if self.failure is not None:
            raise self.failure
        body = (
            {"output_text": "ok"}
            if url.endswith("/responses")
            else {"choices": [{"message": {"content": "ok"}}]}
        )
        return _Response(body)


class _SyncResponse:
    status_code = 200
    headers = {"content-type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def iter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"


class _SyncClient:
    calls: list[dict] = []

    def __init__(self, *, timeout):
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def stream(self, method, url, *, headers, content):
        self.calls.append({"method": method, "url": url, "body": json.loads(content)})
        return _SyncResponse()

    def close(self):
        return None


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_ID", "p49-arch-10")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_VERSION", "1")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600)
    _AsyncClient.calls = []
    _AsyncClient.failure = None


@pytest.fixture
def budget_db(tmp_path: Path):
    db_path = tmp_path / "p49-arch-10.db"
    engine = _engine(db_path)
    Base.metadata.create_all(bind=engine)
    run_schema_migrations(engine, (MIGRATION_059,))
    db = _session(engine)
    try:
        yield db_path, db
    finally:
        db.close()
        engine.dispose()


def _managed_runtime(db, *, max_requests: int = 3):
    project = Project(name="P49 ARCH 10")
    db.add(project)
    db.flush()
    session = SessionModel(
        project_id=project.id,
        name="P49 ARCH 10 session",
        status="running",
        instance_id="p49-arch-10-instance",
    )
    task = Task(
        project_id=project.id, title="resource admission", status=TaskStatus.PENDING
    )
    db.add_all([session, task])
    db.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.PENDING,
    )
    db.add(execution)
    db.commit()
    settings.WORKFLOW_BUDGET_MAX_REQUESTS = max_requests
    assert wl.bind_new_root(db, execution.id).value == "CREATED"
    identity = wl.require_dispatch_identity(
        db, task_execution=execution, session_instance_id=session.instance_id
    )
    runtime = OpenAIChatCompletionsRuntime(db, session.id, task.id)
    runtime.workflow_identity = identity
    runtime.task_execution_id = execution.id
    return runtime, identity


def _invoke(runtime):
    return asyncio.run(
        runtime.invoke_prompt(
            "bounded prompt",
            timeout_seconds=60,
            invocation_options=RuntimeInvocationOptions(max_output_tokens=32),
        )
    )


def test_allowed_request_reaches_transport_and_closes_reservation(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)

    assert _invoke(runtime)["output"] == "ok"
    assert len(_AsyncClient.calls) == 1
    rows = _raw(
        budget_db[0],
        "SELECT status FROM provider_request_reservations WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    )
    assert rows == [(ReservationStatus.COMPLETED.value,)]


def test_exhausted_request_is_refused_before_transport(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db, max_requests=1)
    _invoke(runtime)

    with pytest.raises(wl.WorkflowResourceExhausted) as exc_info:
        _invoke(runtime)

    assert exc_info.value.outcome.value == "PROVIDER_REQUEST_BUDGET_EXHAUSTED"
    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT reserved_requests FROM workflow_budgets WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(1,)]


def test_concurrent_adapters_cannot_exceed_the_allowance(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    first, identity = _managed_runtime(db, max_requests=1)
    second = OpenAIChatCompletionsRuntime(db, None)
    second.workflow_identity = identity
    second.task_execution_id = identity.task_execution_id
    outcomes: list[object] = []

    def invoke(runtime):
        try:
            outcomes.append(_invoke(runtime))
        except Exception as exc:  # the refusal is the observed outcome
            outcomes.append(exc)

    threads = [
        threading.Thread(target=invoke, args=(runtime,)) for runtime in (first, second)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(outcomes) == 2
    assert (
        sum(isinstance(outcome, wl.WorkflowResourceExhausted) for outcome in outcomes)
        == 1
    )
    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT reserved_requests FROM workflow_budgets WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(1,)]


def test_missing_identity_fails_closed_and_disabled_mode_stays_compatible(
    budget_db, monkeypatch
):
    _AsyncClient.calls = []
    _AsyncClient.failure = None
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime = OpenAIChatCompletionsRuntime(db, None)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_ID", "p49-arch-10")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_VERSION", "1")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600)
    with pytest.raises(
        wl.WorkflowLifecycleError, match="provider_workflow_identity_missing"
    ):
        _invoke(runtime)

    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    assert _invoke(runtime)["output"] == "ok"
    assert len(_AsyncClient.calls) == 1


def test_provider_timeout_is_counted_without_free_retry(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    _AsyncClient.failure = httpx.ReadTimeout("mock timeout")
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)

    with pytest.raises(Exception):
        _invoke(runtime)

    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT status FROM provider_request_reservations WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(ReservationStatus.TIMED_OUT.value,)]


def test_expired_deadline_is_refused_before_transport(budget_db, enforced, monkeypatch):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)
    monkeypatch.setattr(
        wb,
        "_trusted_utc_now",
        lambda: datetime.now(timezone.utc) + timedelta(hours=1),
    )

    with pytest.raises(wl.WorkflowResourceExhausted) as exc_info:
        _invoke(runtime)

    assert exc_info.value.outcome.value == "WORKFLOW_INFERENCE_DEADLINE_EXCEEDED"
    assert _AsyncClient.calls == []


def test_cancellation_consumes_the_admitted_request(budget_db, enforced, monkeypatch):
    _, db = budget_db
    _AsyncClient.failure = asyncio.CancelledError()
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)

    with pytest.raises(asyncio.CancelledError):
        _invoke(runtime)

    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT status FROM provider_request_reservations WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(ReservationStatus.CANCELLED.value,)]


@pytest.mark.parametrize(
    ("runtime_type", "client_module"),
    [
        (
            OpenAIResponsesRuntime,
            "app.services.agents.providers.openai_adapter.httpx.AsyncClient",
        ),
        (
            OllamaRuntime,
            "app.services.agents.providers.ollama_adapter.httpx.AsyncClient",
        ),
    ],
)
def test_other_http_owners_share_the_same_admission_boundary(
    budget_db, enforced, monkeypatch, runtime_type, client_module
):
    _, db = budget_db
    monkeypatch.setattr(client_module, _AsyncClient)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "http://responses.test/v1")
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama.test")
    monkeypatch.setattr(settings, "OLLAMA_AGENT_MODEL", "test-model")
    _, identity = _managed_runtime(db)
    runtime = runtime_type(db, None)
    runtime.workflow_identity = identity
    runtime.task_execution_id = identity.task_execution_id

    result = asyncio.run(
        runtime.invoke_prompt(
            "bounded prompt",
            timeout_seconds=60,
            invocation_options=RuntimeInvocationOptions(max_output_tokens=32),
        )
    )

    assert result["output"] == "ok"
    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT status, runtime_role FROM provider_request_reservations "
        "WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(ReservationStatus.COMPLETED.value, "legacy")]


def test_protocol_v2_direct_provider_uses_planning_identity_admission(
    budget_db, enforced, monkeypatch
):
    db_path, db = budget_db
    monkeypatch.setattr(settings, "PLANNING_DIRECT_BASE_URL", "http://direct.test/v1")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_MODEL", "qwen-local")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(settings, "PLANNING_DIRECT_MAX_COMPLETION_TOKENS", 128)
    monkeypatch.setattr(
        "app.services.planning.providers.direct_openai_compatible.httpx.Client",
        _SyncClient,
    )
    project = Project(name="P49 ARCH 10 planning")
    db.add(project)
    db.flush()
    planning = PlanningSession(
        project_id=project.id,
        title="planning",
        prompt="planning",
        status="active",
        generation_id="generation-1",
    )
    db.add(planning)
    db.commit()
    assert wl.bind_planning_root(db, planning.id).value == "CREATED"
    identity = wl.require_planning_identity(db, planning.id, planning.generation_id)
    request = PlanningRequest(
        artifact_kind=PlanningArtifactKind.PLANNING_BRIEF,
        prompt="application-owned planning prompt",
        protocol_input={"bounded": True},
        runtime_options=PlanningRuntimeOptions(timeout_seconds=60),
        reasoning=ReasoningControls(enabled=False),
        sampling=SamplingControls(temperature=0),
    )

    with planning_identity_scope(identity):
        response = DirectOpenAICompatiblePlanningProvider(db).generate(request)

    assert response.candidate_text == "ok"
    assert len(_SyncClient.calls) == 1
    assert _raw(
        db_path,
        "SELECT status FROM provider_request_reservations WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(ReservationStatus.COMPLETED.value,)]
