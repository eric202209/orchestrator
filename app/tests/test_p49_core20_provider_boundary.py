"""Provider-free P49-CORE-20 boundary regressions."""

from __future__ import annotations

import httpx
import pytest
from types import SimpleNamespace
from uuid import uuid4

from app.config import settings
from app.services.agents.interfaces import AgentRuntimeError
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.error_handler import error_handler
from app.services.orchestration.planning.discovery_contract_capture import (
    DiscoveryContractCapture,
)
from app.services.orchestration.planning.read_only_discovery import (
    run_discovery_stage,
)
from app.services.orchestration.invocation_provenance import (
    InvocationProvenanceReference,
    bind_invocation_reference,
    reset_invocation_reference,
)
from app.services.workspace.control_state_paths import ControlStateLocation
from app.services.orchestration.recovery.failure_classifier import FailureClassifier
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from app.services.session.execution_policy import (
    classify_failure,
    is_retry_exempt_category,
)
from app.services.orchestration.phases.failure_flow import handle_task_failure
from app.tests.test_phase36_maint_la1_e3_recovery_retry import (
    _RetrySignal,
    _RetryTask,
    _ctx,
    _noop,
    _prepare_clean_retry,
    _seed,
)


def _official_planning_runtime() -> OpenAIChatCompletionsRuntime:
    return OpenAIChatCompletionsRuntime(
        None,
        session_id=348,
        task_id=399,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.PLANNING,
            backend_name="openai_chat_completions",
            model_family="gpt-6.3-astra",
            adaptation_profile="openai_reasoning",
            provider_endpoint="https://api.openai.com/v1",
        ),
    )


@pytest.mark.asyncio
async def test_official_contract_rejection_retains_typed_provider_details(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(
        settings, "PLANNING_DIRECT_BASE_URL", "https://api.openai.com/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-secret")

    response_body = {
        "error": {
            "type": "invalid_request_error",
            "code": "unsupported_parameter",
            "param": "response_format",
            "message": "Unsupported parameter; Authorization: Bearer test-secret",
        }
    }
    response = httpx.Response(
        400,
        json=response_body,
        request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
    )
    calls: list[dict[str, object]] = []

    class _Client:
        def __init__(self, **kwargs):
            del kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, *, headers, json):
            calls.append({"url": url, "headers": headers, "json": json})
            return response

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)

    with pytest.raises(AgentRuntimeError) as raised:
        capture_path = tmp_path / "discovery.json"
        await _official_planning_runtime().execute_task(
            "Return the accepted Plan document.",
            timeout_seconds=30,
            diagnostic_metadata={
                "stage": "planning",
                "session_id": 348,
                "task_id": 399,
                "task_execution_id": 495,
                "discovery_contract_capture_path": str(capture_path),
                "invocation_attempt_id": "invocation-495-1",
                "discovery_action_sequence": 1,
            },
            invocation_options=RuntimeInvocationOptions(
                max_output_tokens=4096,
                reasoning_enabled=False,
            ),
        )

    error = raised.value
    assert getattr(error, "provider_failure_classification", None) == (
        "provider_request_contract_rejected"
    )
    diagnostics = error.runtime_diagnostics
    assert diagnostics["provider_http_status"] == 400
    assert diagnostics["provider_error_type"] == "invalid_request_error"
    assert diagnostics["provider_error_code"] == "unsupported_parameter"
    assert diagnostics["provider_error_parameter"] == "response_format"
    assert "test-secret" not in str(diagnostics)
    assert calls[0]["json"]["max_completion_tokens"] == 4096
    assert calls[0]["json"]["reasoning_effort"] == "low"
    assert "temperature" not in calls[0]["json"]
    artifact = __import__("json").loads(capture_path.read_text(encoding="utf-8"))
    assert artifact["response"]["http_status"] == 400
    assert artifact["response"]["provider_error"]["provider_error_code"] == (
        "unsupported_parameter"
    )
    assert "test-secret" not in str(artifact)


@pytest.mark.asyncio
async def test_official_success_contract_preserves_schema_and_local_provider_shape(
    monkeypatch,
):
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(
        settings, "PLANNING_DIRECT_BASE_URL", "https://api.openai.com/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    response = httpx.Response(
        200,
        json={
            "id": "chatcmpl-success",
            "model": "gpt-6.3-astra",
            "choices": [
                {
                    "message": {"content": '{"steps": []}'},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 17,
                "completion_tokens": 4,
                "total_tokens": 21,
            },
        },
        request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
    )
    calls: list[dict[str, object]] = []

    class _Client:
        def __init__(self, **kwargs):
            del kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, *, headers, json):
            calls.append({"url": url, "headers": headers, "json": json})
            return response

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    schema = {
        "type": "object",
        "properties": {"steps": {"type": "array"}},
        "required": ["steps"],
        "additionalProperties": False,
    }
    result = await _official_planning_runtime().execute_task(
        "Return the accepted Plan document.",
        timeout_seconds=30,
        invocation_options=RuntimeInvocationOptions(
            max_output_tokens=2048,
            reasoning_enabled=False,
            response_schema=schema,
        ),
    )

    body = calls[0]["json"]
    assert result["output"] == '{"steps": []}'
    assert body["model"] == "gpt-6.3-astra"
    assert body["max_completion_tokens"] == 2048
    assert body["reasoning_effort"] == "low"
    assert body["store"] is False
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == schema
    assert "temperature" not in body
    assert "think" not in body


def test_typed_contract_rejection_is_terminal_but_rate_limit_is_bounded_retryable():
    rejection = AgentRuntimeError("provider request contract rejected")
    rejection.provider_failure_classification = "provider_request_contract_rejected"
    rejection.runtime_diagnostics = {"completion_status": "provider_request_rejected"}

    assert error_handler.should_retry(rejection, "planning") is False
    assert (
        classify_failure(
            str(rejection),
            "openai_chat_completions",
            {
                "failure_phase": "planning",
                "provider_failure_classification": (
                    "provider_request_contract_rejected"
                ),
            },
        )
        == "provider_request_contract_rejected"
    )
    assert is_retry_exempt_category("provider_request_contract_rejected")
    failure_event = FailureClassifier.classify(rejection, None)
    assert failure_event.failure_class == "provider_request_contract_rejected"
    assert RecoveryStrategyRegistry.route(failure_event).strategy == "terminal"

    rate_limit = AgentRuntimeError("provider rate limited")
    rate_limit.provider_failure_classification = "provider_rate_limited"
    assert error_handler.should_retry(rate_limit, "planning") is True
    assert (
        classify_failure(
            str(rate_limit),
            "openai_chat_completions",
            {
                "failure_phase": "planning",
                "provider_failure_classification": "provider_rate_limited",
            },
        )
        == "backend_capacity_limit"
    )


def test_failure_coordinator_stops_contract_rejection_but_retries_rate_limit(
    db_session, tmp_path, monkeypatch
):
    project, session, task, link, execution = _seed(db_session, tmp_path)
    ctx = _ctx(db_session, project, session, task, link, execution, should_retry=True)
    object.__setattr__(ctx, "error_handler", error_handler)
    rejection = AgentRuntimeError("provider request contract rejected")
    rejection.provider_failure_classification = "provider_request_contract_rejected"
    rejection.runtime_diagnostics = {
        "completion_status": "provider_request_rejected",
        "provider_http_status": 400,
    }

    with pytest.raises(AgentRuntimeError):
        handle_task_failure(
            self_task=_RetryTask(),
            ctx=ctx,
            exc=rejection,
            get_latest_session_task_link_fn=lambda *_args, **_kwargs: link,
            write_project_state_snapshot_fn=_noop,
            save_orchestration_checkpoint_fn=_noop,
            record_live_log_fn=_noop,
        )

    db_session.refresh(session)
    db_session.refresh(execution)
    assert session.status == "failed"
    assert execution.failure_category == "provider_request_contract_rejected"

    project, session, task, link, execution = _seed(
        db_session, tmp_path / "rate-limit", session_status="running"
    )
    ctx = _ctx(db_session, project, session, task, link, execution, should_retry=True)
    object.__setattr__(ctx, "error_handler", error_handler)
    _prepare_clean_retry(monkeypatch)
    retry = AgentRuntimeError("provider rate limited")
    retry.provider_failure_classification = "provider_rate_limited"
    retry.runtime_diagnostics = {"completion_status": "provider_http_failed"}

    with pytest.raises(_RetrySignal):
        handle_task_failure(
            self_task=_RetryTask(),
            ctx=ctx,
            exc=retry,
            get_latest_session_task_link_fn=lambda *_args, **_kwargs: link,
            write_project_state_snapshot_fn=_noop,
            save_orchestration_checkpoint_fn=_noop,
            record_live_log_fn=_noop,
        )

    db_session.refresh(session)
    assert session.status == "retry_pending"


def test_discovery_capture_preserves_interleaved_invocation_usage_and_outcomes(
    tmp_path,
):
    path = tmp_path / "discovery-contract.json"
    first = DiscoveryContractCapture(
        path,
        invocation_id="invocation-a",
        action_sequence=1,
    )
    first.record_discovery_request(
        user_prompt="first",
        diagnostic_label="PLANNING_DISCOVERY",
        session_id=10,
        task_id=20,
        task_execution_id=495,
    )
    first.record_http_response(
        status_code=200,
        raw_body=b'{"choices": []}',
        content_type="application/json",
    )
    first.record_response_metadata(
        response_model="gpt-6.3-astra",
        finish_reason="stop",
        usage={"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
    )

    second = DiscoveryContractCapture(
        path,
        invocation_id="invocation-b",
        action_sequence=1,
    )
    second.record_discovery_request(
        user_prompt="second",
        diagnostic_label="PLANNING_DISCOVERY",
        session_id=11,
        task_id=21,
        task_execution_id=495,
    )
    second.record_http_response(
        status_code=400,
        raw_body=b'{"error":{"type":"invalid_request_error"}}',
        content_type="application/json",
    )
    second.record_response_metadata(
        response_model=None,
        finish_reason=None,
        usage=None,
        provider_error={"provider_error_type": "invalid_request_error"},
    )

    import json

    artifact = json.loads(path.read_text(encoding="utf-8"))
    invocations = {
        item["invocation_attempt_id"]: item for item in artifact["invocations"]
    }
    assert set(invocations) == {"invocation-a", "invocation-b"}
    assert (
        invocations["invocation-a"]["actions"][0]["request"]["task_execution_id"] == 495
    )
    assert (
        invocations["invocation-a"]["actions"][0]["response"]["usage"]["total_tokens"]
        == 14
    )
    assert invocations["invocation-b"]["actions"][0]["response"]["http_status"] == 400
    assert invocations["invocation-b"]["actions"][0]["response"]["usage"] is None
    assert artifact["request"]["user_prompt"]["value"] == "second"


def test_production_discovery_stage_uses_bound_invocation_identity(tmp_path):
    class _Planner:
        @staticmethod
        async def _execute_task_with_planning_lock(*args, **kwargs):
            del args, kwargs
            return {"status": "completed", "output": '{"action":"stop"}'}

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    capture_path = tmp_path / "discovery-contract.json"

    def _context():
        return SimpleNamespace(
            read_only_discovery_completed=False,
            read_only_discovery_turns_used=0,
            runtime_service=object(),
            prompt="Inspect the existing implementation.",
            orchestration_state=SimpleNamespace(
                project_context="A bounded provider-free fixture.",
                project_dir=project_dir,
            ),
            control_state_location=ControlStateLocation(
                legacy_root=project_dir,
                project_id=36,
                control_root=tmp_path / "control" / "projects" / "36",
            ),
            emit_live=lambda *args, **kwargs: None,
            session_id=230,
            task_id=280,
            task_execution_id=371,
        )

    invocation_ids = [uuid4().hex, uuid4().hex]
    for invocation_id in invocation_ids:
        reference = InvocationProvenanceReference(
            invocation_attempt_id=invocation_id,
            projection_journal_reference=invocation_id,
            worker_boot_manifest_id=None,
            worker_boot_manifest_digest=None,
            attempt_number=1,
            classification="CORRELATED",
        )
        token = bind_invocation_reference(reference)
        try:
            run_discovery_stage(
                ctx=_context(),
                planning_timeout_seconds=120,
                extract_structured_text=lambda value: str(value),
                planner_service=_Planner,
                emit_phase_event=lambda *args, **kwargs: None,
                capture_path=capture_path,
            )
        finally:
            reset_invocation_reference(token)

    import json

    artifact = json.loads(capture_path.read_text(encoding="utf-8"))
    assert {item["invocation_attempt_id"] for item in artifact["invocations"]} == set(
        invocation_ids
    )
    assert all(item["actions"] for item in artifact["invocations"])
