"""P48-READINESS-01: request parameters at the official OpenAI endpoint.

Provider-free: the request body is captured at the httpx boundary.
"""

from __future__ import annotations

import asyncio

import pytest

from app.config import settings
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions

OFFICIAL = "https://api.openai.com/v1"
NOT_OFFICIAL = [
    "http://ai-gateway.test:8000/v1",
    "https://api.openai.com.attacker.test/v1",
    "https://attacker.test/api.openai.com/v1",
]
BOUNDED = RuntimeInvocationOptions(
    max_output_tokens=2048,
    temperature=0.0,
    reasoning_enabled=False,
    extra_provider_options={"response_format": {"type": "json_object"}},
)


def _sent_body(db, monkeypatch, role, base_url, options):
    for name in (
        "PLANNING_DIRECT_BASE_URL",
        "PLANNING_REPAIR_BASE_URL",
        "DEBUG_REPAIR_BASE_URL",
        "OPENAI_CHAT_COMPLETIONS_BASE_URL",
    ):
        monkeypatch.setattr(settings, name, base_url)
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    bodies: list[dict] = []

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            assert url == f"{base_url}/chat/completions"
            bodies.append(json)
            return _Response()

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    runtime = OpenAIChatCompletionsRuntime(
        db,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=role,
            backend_name="openai_chat_completions",
            model_family="some-model",
            adaptation_profile="ollama_default",
        ),
    )
    result = asyncio.run(
        runtime.execute_task("probe", timeout_seconds=5, invocation_options=options)
    )
    assert result["output"] == "ok"
    (body,) = bodies
    return body


@pytest.mark.parametrize("role", list(BackendRole))
def test_official_endpoint_gets_only_parameters_it_accepts(
    db_session, monkeypatch, role
):
    local = _sent_body(db_session, monkeypatch, role, NOT_OFFICIAL[0], BOUNDED)
    body = _sent_body(db_session, monkeypatch, role, OFFICIAL, BOUNDED)

    assert body == {
        "model": "some-model",
        "messages": local["messages"],
        "stream": False,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": 2048,
        "reasoning_effort": "low",
        "store": False,
    }


@pytest.mark.parametrize("base_url", NOT_OFFICIAL)
def test_other_endpoints_keep_the_existing_request(db_session, monkeypatch, base_url):
    body = _sent_body(db_session, monkeypatch, BackendRole.PLANNING, base_url, BOUNDED)

    assert {key: body[key] for key in body if key != "messages"} == {
        "model": "some-model",
        "temperature": 0.0,
        "stream": False,
        "max_tokens": 2048,
        "think": False,
        "enable_thinking": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_object"},
    }


def test_official_endpoint_without_invocation_options(db_session, monkeypatch):
    body = _sent_body(
        db_session, monkeypatch, BackendRole.COMPLETION_REPAIR, OFFICIAL, None
    )

    assert set(body) == {"model", "messages", "stream", "store"}
