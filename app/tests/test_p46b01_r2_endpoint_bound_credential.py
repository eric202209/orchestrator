"""P46B-01-R2 regressions: endpoint-bound credential resolution.

R1 found that ``OpenAIChatCompletionsRuntime._api_key`` resolved
``OPENAI_CHAT_COMPLETIONS_API_KEY or OPENAI_API_KEY`` regardless of the
resolved endpoint. A local or custom gateway with no gateway credential
therefore received the public OpenAI key as a Bearer token, and the
unauthenticated gateway configuration was not expressible for Execution or for
the repair roles whose role keys are empty.

Provider-free: synthetic sentinel credentials, the outbound request is captured
at the httpx boundary, and every non-UNIX socket connect is refused.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from app.config import settings
from app.services.agents.agent_backends import ExecutionTopology
from app.services.agents.agent_runtime import (
    resolve_execution_topology_for_role,
    resolve_runtime_configuration,
)
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)

PUBLIC_SENTINEL = "sentinel-public-openai-key"
CHAT_SENTINEL = "sentinel-chat-completions-key"
REPAIR_SENTINEL = "sentinel-planning-repair-key"
DEBUG_SENTINEL = "sentinel-debug-repair-key"
PLANNING_SENTINEL = "sentinel-planning-direct-key"

LOCAL_GATEWAY = "http://ai-gateway.test:8000/v1"
CUSTOM_ENDPOINT = "https://llm.example.internal/v1"
OFFICIAL_ENDPOINT = "https://api.openai.com/v1"

REPAIR_ROLES = [
    BackendRole.REPAIR,
    BackendRole.DEBUG_REPAIR,
    BackendRole.COMPLETION_REPAIR,
]


@pytest.fixture(autouse=True)
def _deny_network(monkeypatch):
    original = socket.socket.connect

    def _connect(sock, address):
        if sock.family == socket.AF_UNIX:
            return original(sock, address)
        raise AssertionError(f"network access attempted: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", _connect)


@pytest.fixture(autouse=True)
def _baseline_settings(monkeypatch):
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", PUBLIC_SENTINEL)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", OFFICIAL_ENDPOINT)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_MODEL", "qwen-local")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_BASE_URL", LOCAL_GATEWAY)
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", LOCAL_GATEWAY)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_API_KEY", "")
    monkeypatch.setattr(settings, "DEBUG_REPAIR_BASE_URL", LOCAL_GATEWAY)
    monkeypatch.setattr(settings, "DEBUG_REPAIR_API_KEY", "")


def _runtime(db, role: BackendRole) -> OpenAIChatCompletionsRuntime:
    configuration = RoleRuntimeConfiguration(
        role=role,
        backend_name="openai_chat_completions",
        model_family="qwen-local",
        adaptation_profile="ollama_default",
    )
    return OpenAIChatCompletionsRuntime(
        db, session_id=None, runtime_configuration=configuration
    )


def _capture(monkeypatch) -> dict:
    captured: dict = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": "ok"}}]}

    class _Client:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers=None, json=None):
            captured.update({"url": url, "headers": dict(headers or {})})
            return _Response()

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    return captured


def _dispatch_headers(db, monkeypatch, role: BackendRole) -> dict:
    captured = _capture(monkeypatch)
    asyncio.run(_runtime(db, role).execute_task("probe", timeout_seconds=5))
    return captured


# ---------------------------------------------------------------------------
# A. Custom/local endpoint without an applicable credential
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", [LOCAL_GATEWAY, CUSTOM_ENDPOINT])
def test_execution_custom_endpoint_without_key_sends_no_authorization(
    db_session, monkeypatch, endpoint
):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", endpoint)

    runtime = _runtime(db_session, BackendRole.EXECUTION)
    assert runtime._api_key() == ""
    assert runtime._invocation_api_key(None) == ""

    captured = _dispatch_headers(db_session, monkeypatch, BackendRole.EXECUTION)
    assert captured["url"] == f"{endpoint}/chat/completions"
    assert "Authorization" not in captured["headers"]


@pytest.mark.parametrize(
    "lookalike",
    [
        "https://api.openai.com.attacker.test/v1",
        "https://attacker.test/api.openai.com/v1",
        "https://api.openai.com@attacker.test/v1",
        "https://attacker.test/v1?host=api.openai.com",
    ],
)
def test_official_endpoint_is_not_matched_by_substring(
    db_session, monkeypatch, lookalike
):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", lookalike)
    assert _runtime(db_session, BackendRole.EXECUTION)._api_key() == ""


@pytest.mark.parametrize("role", REPAIR_ROLES)
def test_repair_roles_on_gateway_without_role_key_send_no_authorization(
    db_session, monkeypatch, role
):
    runtime = _runtime(db_session, role)
    assert runtime._base_url == LOCAL_GATEWAY
    assert runtime._api_key() == ""

    captured = _dispatch_headers(db_session, monkeypatch, role)
    assert captured["url"] == f"{LOCAL_GATEWAY}/chat/completions"
    assert "Authorization" not in captured["headers"]


# ---------------------------------------------------------------------------
# B. Custom/local endpoint with an explicit applicable credential
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", [LOCAL_GATEWAY, CUSTOM_ENDPOINT])
def test_execution_custom_endpoint_uses_explicit_chat_key(
    db_session, monkeypatch, endpoint
):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", endpoint)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", CHAT_SENTINEL)

    captured = _dispatch_headers(db_session, monkeypatch, BackendRole.EXECUTION)
    assert captured["headers"]["Authorization"] == f"Bearer {CHAT_SENTINEL}"


def test_repair_role_keys_keep_existing_precedence(db_session, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", CHAT_SENTINEL)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_API_KEY", REPAIR_SENTINEL)

    assert _runtime(db_session, BackendRole.REPAIR)._api_key() == REPAIR_SENTINEL
    assert (
        _runtime(db_session, BackendRole.COMPLETION_REPAIR)._api_key()
        == REPAIR_SENTINEL
    )
    # Debug Repair falls back to the planning-repair key when its own is empty.
    assert _runtime(db_session, BackendRole.DEBUG_REPAIR)._api_key() == (
        REPAIR_SENTINEL
    )
    monkeypatch.setattr(settings, "DEBUG_REPAIR_API_KEY", DEBUG_SENTINEL)
    assert _runtime(db_session, BackendRole.DEBUG_REPAIR)._api_key() == (DEBUG_SENTINEL)


@pytest.mark.parametrize("role", REPAIR_ROLES)
def test_repair_roles_without_role_key_use_explicit_chat_key(
    db_session, monkeypatch, role
):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", CHAT_SENTINEL)
    assert _runtime(db_session, role)._api_key() == CHAT_SENTINEL


# ---------------------------------------------------------------------------
# C. Official OpenAI endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "configured_base",
    ["", OFFICIAL_ENDPOINT, "https://API.OpenAI.com/v1/"],
)
def test_official_endpoint_keeps_public_key(db_session, monkeypatch, configured_base):
    # "" leaves OPENAI_BASE_URL (the official default) as the endpoint.
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", configured_base)

    runtime = _runtime(db_session, BackendRole.EXECUTION)
    assert runtime._api_key() == PUBLIC_SENTINEL

    captured = _dispatch_headers(db_session, monkeypatch, BackendRole.EXECUTION)
    assert captured["headers"]["Authorization"] == f"Bearer {PUBLIC_SENTINEL}"


def test_official_endpoint_explicit_chat_key_overrides_public(db_session, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", CHAT_SENTINEL)
    assert _runtime(db_session, BackendRole.EXECUTION)._api_key() == CHAT_SENTINEL


def test_official_endpoint_without_any_key_sends_no_authorization(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    captured = _dispatch_headers(db_session, monkeypatch, BackendRole.EXECUTION)
    assert "Authorization" not in captured["headers"]


@pytest.mark.parametrize("role", REPAIR_ROLES)
def test_repair_role_on_official_endpoint_keeps_public_key(
    db_session, monkeypatch, role
):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", OFFICIAL_ENDPOINT)
    monkeypatch.setattr(settings, "DEBUG_REPAIR_BASE_URL", OFFICIAL_ENDPOINT)
    assert _runtime(db_session, role)._api_key() == PUBLIC_SENTINEL


# ---------------------------------------------------------------------------
# Planning and low-resource compatibility
# ---------------------------------------------------------------------------


def test_planning_credential_behavior_unchanged(db_session, monkeypatch):
    runtime = _runtime(db_session, BackendRole.PLANNING)
    assert runtime._base_url == LOCAL_GATEWAY
    assert runtime._api_key() == ""
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", PLANNING_SENTINEL)
    assert runtime._api_key() == PLANNING_SENTINEL


def test_low_resource_single_model_credential_unchanged(db_session, monkeypatch):
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", True)
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", PLANNING_SENTINEL)
    for role in (BackendRole.EXECUTION, *REPAIR_ROLES):
        assert _runtime(db_session, role)._api_key() == PLANNING_SENTINEL


# ---------------------------------------------------------------------------
# D2 activation configuration (provider-free resolution)
# ---------------------------------------------------------------------------


def test_d2_activation_configuration_resolves_structured_local_unauthenticated(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "EXECUTION_MODEL", "qwen-local")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", LOCAL_GATEWAY)
    monkeypatch.setattr(settings, "PLANNING_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "DEBUG_REPAIR_BACKEND", "openai_chat_completions")
    # Production default: Completion Repair resolves through REPAIR_BACKEND
    # before it could inherit EXECUTION_BACKEND.
    monkeypatch.setattr(settings, "REPAIR_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "COMPLETION_REPAIR_BACKEND", None)

    assert (
        resolve_execution_topology_for_role(db_session, BackendRole.EXECUTION)
        is ExecutionTopology.STRUCTURED_ORCHESTRATOR
    )
    for role in BackendRole:
        configuration = resolve_runtime_configuration(db_session, role)
        assert configuration.backend_name == "openai_chat_completions", role
        runtime = OpenAIChatCompletionsRuntime(
            db_session, session_id=None, runtime_configuration=configuration
        )
        assert runtime._invocation_base_url(None) == LOCAL_GATEWAY, role
        assert runtime._invocation_api_key(None) == "", role
