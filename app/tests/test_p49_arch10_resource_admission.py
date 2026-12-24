"""Provider-free integration checks for the Phase 49 resource seam."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.config import Settings, settings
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
    PlanningProviderExecutionError,
    PlanningRequest,
    PlanningRuntimeOptions,
    ReasoningControls,
    SamplingControls,
)
from app.services.planning.providers.direct_openai_compatible import (
    DirectOpenAICompatiblePlanningProvider,
    _reported_usage,
)
from app.services.planning.providers.openclaw import OpenClawPlanningProvider
from app.services.agents.providers.ollama_adapter import OllamaRuntime
from app.services.agents.providers.openai_adapter import OpenAIResponsesRuntime
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.interfaces import RuntimeBackendResult
from app.services.agents.openclaw_service import OpenClawSessionService
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.execution import workflow_lifecycle as wl
from app.services.execution import workflow_budget as wb
from app.services.execution.workflow_lifecycle import planning_identity_scope
from app.services.orchestration.execution.step_dispatch import (
    _persist_runtime_backend_result,
)
from app.services.orchestration.planning.planner import PlannerService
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
    usage: dict | None = None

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
        if self.usage is not None:
            body["usage"] = self.usage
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
    _AsyncClient.usage = None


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


def _attempt_usage(db_path, execution_id):
    return _raw(
        db_path,
        "SELECT tokens_in, tokens_out, token_source FROM task_executions WHERE id = ?",
        (execution_id,),
    )[0]


def test_usage_accumulates_per_attempt_and_stays_attributed_to_each_request(
    budget_db, enforced, monkeypatch
):
    path, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, _ = _managed_runtime(db)
    execution_id = runtime.task_execution_id

    _AsyncClient.usage = {"prompt_tokens": 100, "completion_tokens": 0}
    _invoke(runtime)
    _AsyncClient.usage = {"prompt_tokens": 40, "completion_tokens": 7}
    runtime.backend_role = "repair"
    _invoke(runtime)
    assert _attempt_usage(path, execution_id) == (140, 7, "provider_usage")

    # The step result repeats settled usage; it must not replace the total.
    _persist_runtime_backend_result(
        db,
        execution_id,
        RuntimeBackendResult(
            backend_id="b",
            role="execution",
            success=True,
            exit_reason="completed",
            output="ok",
            duration_seconds=0.1,
            tokens_in=40,
            tokens_out=7,
            token_source="openai_usage",
        ),
    )
    db.commit()
    assert _attempt_usage(path, execution_id) == (140, 7, "provider_usage")

    # A request without a report makes the total partial, never smaller.
    _AsyncClient.failure = httpx.ReadTimeout("late")
    with pytest.raises(Exception, match="timed out"):
        _invoke(runtime)
    assert _attempt_usage(path, execution_id) == (140, 7, "provider_usage_partial")

    records = [
        json.loads(row[0])
        for row in _raw(
            path,
            "SELECT log_metadata FROM log_entries "
            "WHERE message = '[TOKEN_USAGE_RECORDED]' ORDER BY id",
            (),
        )
    ]
    assert [
        (r["request_ordinal"], r["runtime_role"], r["tokens_in"], r["token_source"])
        for r in records
    ] == [
        (1, records[0]["runtime_role"], 100, "provider_usage"),
        (2, "repair", 40, "provider_usage"),
        (3, "repair", None, "provider_usage_unavailable"),
    ]
    assert {r["task_execution_id"] for r in records} == {execution_id}
    assert records[2]["reservation_status"] == "TIMED_OUT"


def test_usage_is_recorded_once_per_request_without_enforcement(
    budget_db, enforced, monkeypatch
):
    path, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)
    execution_id = runtime.task_execution_id
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)

    _AsyncClient.usage = {"prompt_tokens": 100, "completion_tokens": 5}
    _invoke(runtime)
    _invoke(runtime)
    _persist_runtime_backend_result(
        db,
        execution_id,
        RuntimeBackendResult(
            backend_id="b",
            role="execution",
            success=True,
            exit_reason="completed",
            output="ok",
            duration_seconds=0.1,
            tokens_in=100,
            tokens_out=5,
            token_source="openai_usage",
        ),
    )
    db.commit()
    assert _attempt_usage(path, execution_id) == (200, 10, "provider_usage")

    _AsyncClient.usage = None
    _invoke(runtime)
    assert _attempt_usage(path, execution_id) == (200, 10, "provider_usage_partial")

    records = [
        json.loads(row[0])
        for row in _raw(
            path,
            "SELECT log_metadata FROM log_entries "
            "WHERE message = '[TOKEN_USAGE_RECORDED]' ORDER BY id",
            (),
        )
    ]
    assert [r["tokens_in"] for r in records] == [100, 100, None]
    assert {r["task_execution_id"] for r in records} == {execution_id}
    assert {r["reservation_uuid"] for r in records} == {None}
    # Observation only: nothing was reserved.
    assert _raw(
        path,
        "SELECT reserved_requests FROM workflow_budgets WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(0,)]


def test_unreported_usage_is_unavailable_not_zero_and_cannot_change_settlement(
    budget_db, enforced, monkeypatch
):
    path, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, _ = _managed_runtime(db)
    _invoke(runtime)
    assert _attempt_usage(path, runtime.task_execution_id) == (
        None,
        None,
        "provider_usage_unavailable",
    )

    def lost(*_args, **_kwargs):
        raise RuntimeError("usage store unavailable")

    monkeypatch.setattr(wl, "record_provider_usage", lost)
    assert _invoke(runtime)["output"] == "ok"
    assert _raw(path, "SELECT status FROM provider_request_reservations", ()) == [
        ("COMPLETED",),
        ("COMPLETED",),
    ]


@pytest.mark.parametrize(
    "reported, expected",
    [
        ({"input_tokens": 3, "output_tokens": 2}, (3, 2, None)),
        ({"prompt_eval_count": 5, "eval_count": 1}, (5, 1, None)),
        ({"prompt_tokens": 0, "total_tokens": 4}, (0, None, 4)),
        ({"prompt_tokens": True, "completion_tokens": "7"}, None),
        ({}, None),
        ("bad", None),
    ],
)
def test_usage_normalization_keeps_missing_counts_missing(reported, expected):
    usage = wb.normalize_provider_usage(reported)
    assert (tuple(usage.values()) if usage else None) == expected


@pytest.mark.parametrize(
    "body",
    [
        b'{"choices": [], "usage": {"prompt_tokens": 9}}',
        b'data: {"choices": []}\n\ndata: {"usage": {"prompt_tokens": 9}}\n\n'
        b"data: [DONE]\n\n",
    ],
)
def test_direct_planning_usage_is_read_from_either_response_mode(body):
    assert _reported_usage(body) == {"prompt_tokens": 9}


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


def test_enforced_openclaw_runtime_refuses_before_opaque_dispatch(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    _, identity = _managed_runtime(db)
    monkeypatch.setattr(settings, "AGENT_BACKEND", "local_openclaw")
    runtime = OpenClawSessionService(db, identity.session_id, identity.task_id)
    runtime.workflow_identity = identity
    runtime.task_execution_id = identity.task_execution_id
    dispatched = []

    async def unexpected_dispatch(*_args, **_kwargs):
        dispatched.append(True)
        raise AssertionError("opaque OpenClaw dispatch was reached")

    monkeypatch.setattr(runtime, "execute_task_with_streaming", unexpected_dispatch)

    with pytest.raises(wl.WorkflowEnforcementUnsupported) as exc_info:
        asyncio.run(runtime.execute_task("opaque provider work"))

    assert exc_info.value.backend == "local_openclaw"
    assert exc_info.value.runtime_role == "legacy"
    assert dispatched == []


def test_enforced_openclaw_planning_refusal_keeps_unsupported_classification(
    budget_db, enforced, monkeypatch, tmp_path
):
    _, db = budget_db
    # Backend readiness requires an OpenClaw CLI on the host; CI has none.
    # The stub is never executed: enforcement refuses before dispatch.
    cli_path = tmp_path / "openclaw"
    cli_path.write_text("#!/bin/sh\n", encoding="utf-8")
    cli_path.chmod(0o755)
    monkeypatch.setattr(settings, "OPENCLAW_CLI_PATH", str(cli_path))
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "PLANNING_BACKEND", "local_openclaw")
    monkeypatch.setattr(settings, "PLANNER_MODEL", "qwen-local")
    request = PlanningRequest(
        artifact_kind=PlanningArtifactKind.PLANNING_BRIEF,
        prompt="planning prompt",
        protocol_input={"bounded": True},
        runtime_options=PlanningRuntimeOptions(timeout_seconds=60),
    )

    with pytest.raises(PlanningProviderExecutionError) as exc_info:
        OpenClawPlanningProvider(db).generate(request)

    assert exc_info.value.classification == "workflow_enforcement_unsupported"
    assert wl.is_workflow_dispatch_refusal(exc_info.value)


def test_typed_enforcement_refusal_does_not_enter_planning_fallback(
    budget_db, enforced, monkeypatch
):
    _, session_db = budget_db
    fallback_calls = []

    class ParentRuntime:
        db = session_db
        session_id = 1
        task_id = 1
        runtime_configuration = object()

        @staticmethod
        def get_backend_metadata():
            fallback_calls.append("metadata")
            return {"backend": "local_openclaw"}

    class RefusingRuntime:
        backend_descriptor = type("Descriptor", (), {"name": "local_openclaw"})()

        async def invoke_prompt(self, *_args, **_kwargs):
            raise wl.WorkflowEnforcementUnsupported(
                runtime_role="repair", backend="local_openclaw"
            )

    created = []

    def create_runtime(*_args, **_kwargs):
        created.append(True)
        return RefusingRuntime()

    monkeypatch.setattr(
        "app.services.agents.agent_runtime.create_agent_runtime", create_runtime
    )

    with pytest.raises(wl.WorkflowEnforcementUnsupported):
        asyncio.run(
            PlannerService._invoke_repair_prompt(
                ParentRuntime(), "repair prompt", 5, allow_registry_fallback=True
            )
        )

    assert created == [True]
    assert fallback_calls == []


def test_disabled_openclaw_runtime_keeps_legacy_dispatch_behavior(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    _, identity = _managed_runtime(db)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_BACKEND", "local_openclaw")
    runtime = OpenClawSessionService(db, identity.session_id, identity.task_id)
    dispatched = []

    async def legacy_dispatch(*_args, **_kwargs):
        dispatched.append(True)
        return {"status": "completed", "output": "legacy"}

    monkeypatch.setattr(runtime, "execute_task_with_streaming", legacy_dispatch)

    result = asyncio.run(runtime.execute_task("legacy provider work"))

    assert result["output"] == "legacy"
    assert dispatched == [True]


def test_direct_runtime_is_not_refused_by_global_openclaw_label(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)
    monkeypatch.setattr(settings, "AGENT_BACKEND", "local_openclaw")

    assert _invoke(runtime)["output"] == "ok"
    assert len(_AsyncClient.calls) == 1
    assert _raw(
        budget_db[0],
        "SELECT status FROM provider_request_reservations WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(ReservationStatus.COMPLETED.value,)]


def test_enforced_chat_payload_has_role_output_cap_and_input_bound(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)
    runtime.backend_role = "execution"

    with pytest.raises(wl.WorkflowInputLimitExceeded) as exc_info:
        asyncio.run(
            runtime.invoke_prompt(
                "x" * 40_000,
                timeout_seconds=60,
            )
        )

    assert exc_info.value.input_bytes > exc_info.value.max_input_bytes
    assert exc_info.value.max_input_bytes == 32_768
    assert _AsyncClient.calls == []
    assert _raw(
        budget_db[0],
        "SELECT reserved_requests FROM workflow_budgets WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(0,)]

    assert (
        asyncio.run(runtime.invoke_prompt("x" * 20_000, timeout_seconds=60))["output"]
        == "ok"
    )
    first_payload = _AsyncClient.calls[0]["kwargs"]["json"]
    output_key = (
        "max_completion_tokens"
        if "max_completion_tokens" in first_payload
        else "max_tokens"
    )
    assert first_payload[output_key] == 2048

    _AsyncClient.calls.clear()
    asyncio.run(
        runtime.invoke_prompt(
            "small",
            timeout_seconds=60,
            invocation_options=RuntimeInvocationOptions(max_output_tokens=9999),
        )
    )
    second_payload = _AsyncClient.calls[0]["kwargs"]["json"]
    output_key = (
        "max_completion_tokens"
        if "max_completion_tokens" in second_payload
        else "max_tokens"
    )
    assert second_payload[output_key] == 2048


def test_admitted_workflow_rejects_live_input_policy_change_before_transport(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    runtime, identity = _managed_runtime(db)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_INPUT_BYTES", 65_536)

    with pytest.raises(wl.WorkflowLifecycleError) as exc_info:
        asyncio.run(runtime.invoke_prompt("x" * 20_000, timeout_seconds=60))

    assert exc_info.value.reason == "workflow_policy_changed"
    assert _AsyncClient.calls == []
    assert _raw(
        budget_db[0],
        "SELECT reserved_requests FROM workflow_budgets WHERE workflow_uuid = ?",
        (identity.workflow_uuid,),
    ) == [(0,)]


def test_configured_input_policy_has_finite_validated_bounds():
    assert (
        Settings(
            _env_file=None,
            WORKFLOW_BUDGET_MAX_INPUT_BYTES=16_384,
        ).WORKFLOW_BUDGET_MAX_INPUT_BYTES
        == 16_384
    )
    with pytest.raises(ValueError, match="WORKFLOW_BUDGET_MAX_INPUT_BYTES"):
        Settings(_env_file=None, WORKFLOW_BUDGET_MAX_INPUT_BYTES=65_537)


def test_enforcement_disabled_keeps_input_bound_compatibility(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_INPUT_BYTES", 16_384)

    assert (
        wl.require_provider_input_bound(
            b"x" * 20_000,
            stage="planning",
            runtime_role="planning",
        )
        == 20_000
    )


def test_concurrent_adapters_cannot_exceed_the_allowance(
    budget_db, enforced, monkeypatch
):
    _, db = budget_db
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        _AsyncClient,
    )
    first, identity = _managed_runtime(db, max_requests=1)
    # A Session is not thread-safe: each concurrent runtime needs its own, as
    # separate workers have in production. Sharing one raced on the sqlite
    # connection (InterfaceError) instead of exercising the allowance.
    second_db = _session(db.get_bind())
    second = OpenAIChatCompletionsRuntime(second_db, None)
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
    second_db.close()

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
