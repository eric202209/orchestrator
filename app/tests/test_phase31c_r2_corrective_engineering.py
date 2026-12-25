"""Narrow Phase 31C-R2 runtime and planning convergence regressions."""

import pytest

from app.config import settings
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.agent_runtime import (
    BackendRole,
    RuntimeCapabilityError,
    create_agent_runtime,
    validate_runtime_capabilities,
)


def test_repair_dispatch_rejects_effective_context_below_planning_requirement():
    descriptor = get_backend_descriptor("openai_chat_completions")

    with pytest.raises(RuntimeCapabilityError, match="16000"):
        validate_runtime_capabilities(
            descriptor,
            BackendRole.DEBUG_REPAIR,
            effective_context_tokens=8192,
        )


def test_repair_dispatch_accepts_declared_context_for_single_model_profile(
    monkeypatch,
):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "http://repair.test/v1")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "repair-model")
    descriptor = get_backend_descriptor("openai_chat_completions")

    result = validate_runtime_capabilities(
        descriptor,
        BackendRole.REPAIR,
        effective_context_tokens=16384,
    )

    assert result["effective_context_tokens"] == 16384
    assert result["role"] == "repair"


def test_unconfigured_repair_is_refused_unless_ollama_provides_the_server(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "repair-model")
    with pytest.raises(RuntimeCapabilityError, match="endpoint is not configured"):
        validate_runtime_capabilities(
            get_backend_descriptor("openai_chat_completions"),
            BackendRole.REPAIR,
            effective_context_tokens=16384,
        )
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama.test:11434")
    monkeypatch.setattr(settings, "OLLAMA_AGENT_MODEL", "repair-model")
    result = validate_runtime_capabilities(
        get_backend_descriptor("direct_ollama"),
        BackendRole.REPAIR,
        effective_context_tokens=16384,
    )
    assert result["role"] == "repair"


def test_explicit_debug_runtime_factory_rejects_low_context(db_session, monkeypatch):
    monkeypatch.setattr(settings, "DEBUG_REPAIR_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "REPAIR_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "DEBUG_REPAIR_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 8192)

    with pytest.raises(RuntimeCapabilityError, match="16000"):
        create_agent_runtime(
            db_session,
            session_id=None,
            role=BackendRole.DEBUG_REPAIR,
        )
