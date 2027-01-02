"""PHASE35-PTR1 provider-timeout ownership characterization."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx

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
        raise httpx.ReadTimeout("provider-free PTR1 timeout")


def _run_chat_probe(options):
    class _Runtime(OpenAIChatCompletionsRuntime):
        _base_url = "http://ptr1.invalid/v1"

    runtime = _Runtime.__new__(_Runtime)
    runtime.backend_role = "planning"
    runtime.runtime_configuration = SimpleNamespace(adaptation_profile="ptr1")
    runtime._api_key = lambda: ""
    runtime._model_name = lambda: "ptr1-model"
    try:
        asyncio.run(
            runtime._chat(
                system="system",
                user="probe",
                timeout_seconds=1,
                invocation_options=options,
            )
        )
    except Exception as exc:  # pragma: no cover - assertion below owns outcome
        return type(exc).__name__, str(exc)
    raise AssertionError("timeout probe unexpectedly completed")


def test_legacy_transport_adds_cleanup_margin_exact_contract_does_not(monkeypatch):
    monkeypatch.setattr(
        openai_chat_adapter.httpx, "AsyncClient", _ImmediateTimeoutClient
    )

    legacy_error = _run_chat_probe(None)
    exact_error = _run_chat_probe(RuntimeInvocationOptions(timeout_seconds=1))

    assert _ImmediateTimeoutClient.timeouts[-2:] == [31, 1]
    assert legacy_error[0] == exact_error[0] == "AgentRuntimeError"
    assert "after 1s" in legacy_error[1]
    assert "after 1s" in exact_error[1]
