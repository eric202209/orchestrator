"""PHASE36-PT2 provider-free logical deadline enforcement regressions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

from app.services.agents.interfaces import AgentRuntimeError
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions


class _ImmediateTimeoutClient:
    timeouts: list[float] = []

    def __init__(self, *, timeout):
        self.timeouts.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def post(self, *_args, **_kwargs):
        raise httpx.ReadTimeout("provider-free PT2 timeout")


def _chat_timeout(runtime, *, timeout_seconds=1):
    try:
        asyncio.run(
            runtime._chat(
                system="system",
                user="probe",
                timeout_seconds=timeout_seconds,
                invocation_options=None,
            )
        )
    except Exception as exc:  # pragma: no cover - assertions own the outcome
        return exc
    raise AssertionError("timeout probe unexpectedly completed")


def _chat_runtime():
    runtime = OpenAIChatCompletionsRuntime.__new__(OpenAIChatCompletionsRuntime)
    runtime.backend_role = "planning"
    runtime.runtime_configuration = SimpleNamespace(adaptation_profile="pt2")
    runtime._invocation_base_url = lambda _options: "http://pt2.invalid/v1"
    runtime._invocation_api_key = lambda _options: ""
    runtime._model_name = lambda: "pt2-model"
    return runtime


def _timeout_runtime_diagnostics(*, logical=1, transport=31):
    return {
        "timed_out": True,
        "timeout_boundary": "provider_deadline",
        "timeout_seconds": logical,
        "configured_logical_timeout_seconds": logical,
        "effective_logical_deadline_seconds": logical,
        "effective_transport_timeout_seconds": transport,
    }


def test_openai_chat_transport_margin_and_timeout_classification(monkeypatch):
    _ImmediateTimeoutClient.timeouts.clear()
    monkeypatch.setattr(
        openai_chat_adapter.httpx, "AsyncClient", _ImmediateTimeoutClient
    )
    error = _chat_timeout(_chat_runtime())

    assert _ImmediateTimeoutClient.timeouts == [31]
    assert error.provider_failure_classification == "provider_timeout"
    assert "logical deadline" in str(error)
    diagnostics = error.runtime_diagnostics
    assert diagnostics["configured_logical_timeout_seconds"] == 1
    assert diagnostics["effective_logical_deadline_seconds"] == 1
    assert diagnostics["effective_transport_timeout_seconds"] == 31


def test_openai_chat_production_grounding_policy_uses_270_transport(monkeypatch):
    _ImmediateTimeoutClient.timeouts.clear()
    monkeypatch.setattr(
        openai_chat_adapter.httpx, "AsyncClient", _ImmediateTimeoutClient
    )
    error = _chat_timeout(_chat_runtime(), timeout_seconds=240)

    assert _ImmediateTimeoutClient.timeouts == [270]
    assert error.provider_failure_classification == "provider_timeout"
    assert error.runtime_diagnostics["configured_logical_timeout_seconds"] == 240
    assert error.runtime_diagnostics["effective_logical_deadline_seconds"] == 240
    assert error.runtime_diagnostics["effective_transport_timeout_seconds"] == 270


def test_timeout_contract_does_not_require_exact_invocation_options(monkeypatch):
    _ImmediateTimeoutClient.timeouts.clear()
    monkeypatch.setattr(
        openai_chat_adapter.httpx, "AsyncClient", _ImmediateTimeoutClient
    )
    runtime = _chat_runtime()
    error = _chat_timeout(runtime)

    assert isinstance(error, AgentRuntimeError)
    assert _ImmediateTimeoutClient.timeouts[-1] == 31
    assert RuntimeInvocationOptions(timeout_seconds=1).uses_legacy_chat_shape is False
