"""P45-OPS-08 provider-native execution containment admission."""

import asyncio

import pytest

from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.openclaw_service import (
    OpenClawSessionError,
    OpenClawSessionService,
)
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxLocalExecutionRefused,
    require_protected_provider_execution,
)


def test_provider_native_execution_requires_protected_route() -> None:
    with pytest.raises(
        SandboxLocalExecutionRefused,
        match="generated_code_containment_required:provider_native_tool_execution",
    ):
        require_protected_provider_execution(
            backend_name="local_openclaw",
            backend_role="execution",
            supports_tool_execution=True,
        )


def test_planning_and_structured_provider_routes_are_not_blocked() -> None:
    require_protected_provider_execution(
        backend_name="local_openclaw",
        backend_role="planning",
        supports_tool_execution=True,
    )
    require_protected_provider_execution(
        backend_name="openai_chat_completions",
        backend_role="execution",
        supports_tool_execution=False,
    )


def test_openclaw_execution_refuses_before_local_process_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = object.__new__(OpenClawSessionService)
    service.backend_descriptor = get_backend_descriptor("local_openclaw")
    service.backend_role = "execution"

    async def fail_if_spawned(*_args, **_kwargs):
        raise AssertionError("uncontained provider process was spawned")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_if_spawned)
    with pytest.raises(
        OpenClawSessionError,
        match="generated_code_containment_required:provider_native_tool_execution",
    ):
        asyncio.run(
            service.execute_task_with_streaming(
                "synthetic bounded task", timeout_seconds=1
            )
        )
