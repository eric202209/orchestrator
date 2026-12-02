"""P45-OPS-09 structured-provider role-selection and route coverage."""

import asyncio
import json
from pathlib import Path

from app.config import settings
from app.services.agents.agent_runtime import (
    create_agent_runtime,
    resolve_runtime_configuration,
    validate_runtime_provider_contract,
)
from app.services.agents.agent_backends import ExecutionTopology, get_backend_descriptor
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.orchestration.phases.completion_flow import _attempt_completion_repair
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_p43_product25a_r1_c2_verification_admission import (
    INIT,
    PAGING,
    _u3_plan,
)
from app.tests.test_phase13b_e51_completion_repair_fast_route_telemetry import (
    _FakeFastRuntime,
    _completion_validation,
    _seed_ctx,
)


class _ProviderResponse:
    status_code = 200
    headers = {"x-request-id": "p45-ops09-fixture"}

    def __init__(self, body: dict):
        self._body = body
        self.content = json.dumps(body).encode("utf-8")

    def json(self):
        return self._body

    def raise_for_status(self):
        return None


class _ProviderClient:
    response: _ProviderResponse

    def __init__(self, response: _ProviderResponse):
        self.response = response
        self.requests: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, *, headers, json):
        self.requests.append({"url": url, "headers": headers, "json": json})
        return self.response


def test_unset_completion_repair_uses_structured_repair_lane(db_session, monkeypatch):
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "AGENT_BACKEND", "local_openclaw")
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "local_openclaw")
    monkeypatch.setattr(settings, "REPAIR_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "COMPLETION_REPAIR_BACKEND", None)
    monkeypatch.setattr(settings, "COMPLETION_REPAIR_MODEL", "")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "qwen-local")
    monkeypatch.setattr(
        settings, "PLANNING_REPAIR_BASE_URL", "http://ai-gateway:8000/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_REPAIR_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 16_000)

    configuration = resolve_runtime_configuration(
        db_session, BackendRole.COMPLETION_REPAIR
    )

    assert configuration.backend_name == "openai_chat_completions"
    assert configuration.model_family == "qwen-local"
    readiness = validate_runtime_provider_contract(
        db_session,
        BackendRole.COMPLETION_REPAIR,
        runtime_configuration=configuration,
    )
    assert readiness["provider_ready"] is True

    runtime = create_agent_runtime(
        db_session, session_id=None, role=BackendRole.COMPLETION_REPAIR
    )
    assert runtime.backend_descriptor.name == "openai_chat_completions"


def test_structured_provider_response_reaches_plan_validator_without_effects(
    db_session, monkeypatch, tmp_path: Path
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(
        settings, "PLANNING_DIRECT_BASE_URL", "http://ai-gateway:8000/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_JSON_SCHEMA_MODE_ENABLED", False)

    (tmp_path / "pagekit").mkdir()
    (tmp_path / "pagekit" / "__init__.py").write_text(INIT, encoding="utf-8")
    original_paging = PAGING
    (tmp_path / "pagekit" / "paging.py").write_text(original_paging, encoding="utf-8")
    (tmp_path / "pagekit" / "links.py").write_text(
        "def page_numbers(page):\n    return []\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_page_window_acceptance.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )

    plan = _u3_plan()
    provider = _ProviderClient(
        _ProviderResponse(
            {
                "id": "p45-ops09-response",
                "model": "qwen-local",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": json.dumps(plan)},
                        "finish_reason": "stop",
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(
        "app.services.agents.providers.openai_chat_adapter.httpx.AsyncClient",
        lambda **_kwargs: provider,
    )
    runtime = OpenAIChatCompletionsRuntime(
        db_session,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.PLANNING,
            backend_name="openai_chat_completions",
            model_family="qwen-local",
            adaptation_profile="ollama_default",
        ),
    )
    options = PlannerService.planning_generation_invocation_options(runtime)

    result = asyncio.run(
        runtime.execute_task(
            "Add page_window and preserve the acceptance test.",
            diagnostic_label="PLANNING",
            invocation_options=options,
        )
    )
    parsed_plan = json.loads(result["output"])
    verdict = ValidatorService.validate_plan(
        parsed_plan,
        output_text=result["output"],
        task_prompt=(
            "Add page_window(page, radius) next to page_numbers and export it. "
            "Independent acceptance contract (required): python -m pytest "
            "tests/test_page_window_acceptance.py -q"
        ),
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert provider.requests[0]["url"] == "http://ai-gateway:8000/v1/chat/completions"
    assert parsed_plan == plan
    assert verdict.accepted, verdict.reasons
    assert (tmp_path / "pagekit" / "paging.py").read_text(encoding="utf-8") == (
        original_paging
    )


def test_native_parent_completion_repair_uses_role_owned_structured_runtime(
    db_session, monkeypatch, tmp_path: Path
):
    ctx, parent_runtime = _seed_ctx(db_session, tmp_path)
    parent_runtime.backend_descriptor = get_backend_descriptor("local_openclaw")
    structured_runtime = _FakeFastRuntime("not json")
    monkeypatch.setattr(
        "app.services.orchestration.phases.completion_flow._create_completion_repair_runtime",
        lambda *_args: structured_runtime,
    )
    monkeypatch.setattr(settings, "COMPLETION_REPAIR_BACKEND", None)
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "REPAIR_BACKEND", "openai_chat_completions")

    _attempt_completion_repair(
        ctx=ctx,
        completion_validation=_completion_validation(),
        save_orchestration_checkpoint_fn=lambda *args, **kwargs: None,
    )

    assert structured_runtime.prompts
    assert not parent_runtime.prompts
