"""OpenAI Responses runtime adapter."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.services.observability import (
    build_text_trace_payload,
    start_langfuse_observation,
    update_langfuse_observation,
)
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.interfaces import (
    AgentInterfaceDescriptor,
    AgentRuntimeError,
    ContextWindowPolicy,
    RetryStrategy,
    UnsupportedCapabilityError,
)
from app.services.execution.workflow_budget import ReservationStatus
from app.services.execution.workflow_lifecycle import admit_provider_request
from app.services.agents.runtime_configuration import RuntimeConfiguration
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.model_adaptation import (
    get_adaptation_profile,
    resolve_adaptation_profile,
)
from app.services.workspace.system_settings import get_effective_agent_model_family


class OpenAIResponsesRuntime:
    """Runtime adapter for text/planning work via the OpenAI Responses API."""

    def __init__(
        self,
        db: Session,
        session_id: Optional[int],
        task_id: Optional[int] = None,
        *,
        use_demo_mode: Optional[bool] = None,
        runtime_configuration: RuntimeConfiguration | None = None,
    ) -> None:
        self.db = db
        self.session_id = session_id
        self.task_id = task_id
        self.use_demo_mode = use_demo_mode
        self.runtime_configuration = runtime_configuration
        backend_name = (
            runtime_configuration.backend_name
            if runtime_configuration
            else "openai_responses_api"
        )
        self.backend_descriptor = get_backend_descriptor(backend_name)
        self.backend_role: Optional[str] = (
            runtime_configuration.role.value if runtime_configuration else None
        )
        self.response_session_key = (
            f"openai:session:{task_id or session_id or int(time.time())}"
        )

    async def create_session(
        self, task_description: str, context: Optional[dict[str, Any]] = None
    ) -> str:
        return self.response_session_key

    async def execute_task(
        self,
        prompt: str,
        timeout_seconds: int = 300,
        log_callback: Any = None,
        *,
        diagnostic_label: Optional[str] = None,
        diagnostic_metadata: Optional[dict[str, Any]] = None,
        **kwargs,
    ) -> dict[str, Any]:
        del diagnostic_label
        del diagnostic_metadata
        return await self.invoke_prompt(
            prompt,
            timeout_seconds=timeout_seconds,
            source_brain="cloud",
            session_prefix="direct",
            invocation_options=kwargs.get("invocation_options"),
        )

    async def invoke_prompt(
        self,
        prompt: str,
        *,
        timeout_seconds: int = 180,
        source_brain: str = "local",
        session_prefix: str = "planning",
        isolate_workspace_context: bool = False,
        no_output_timeout_seconds: Optional[int] = None,
        invocation_options: RuntimeInvocationOptions | None = None,
    ) -> dict[str, Any]:
        del isolate_workspace_context
        del no_output_timeout_seconds
        api_key = (settings.OPENAI_API_KEY or "").strip()
        if not api_key:
            raise AgentRuntimeError(
                "OPENAI_API_KEY is not configured for the OpenAI Responses backend."
            )

        base_url = settings.OPENAI_BASE_URL.rstrip("/")
        api_key = (settings.OPENAI_API_KEY or "").strip()
        if invocation_options is not None and self.backend_role in {
            "repair",
            "debug_repair",
            "completion_repair",
        }:
            if self.backend_role == "debug_repair":
                base_url = (
                    settings.DEBUG_REPAIR_BASE_URL
                    or settings.PLANNING_REPAIR_BASE_URL
                    or base_url
                ).rstrip("/")
                api_key = (
                    settings.DEBUG_REPAIR_API_KEY
                    or settings.PLANNING_REPAIR_API_KEY
                    or api_key
                ).strip()
            else:
                base_url = (settings.PLANNING_REPAIR_BASE_URL or base_url).rstrip("/")
                api_key = (settings.PLANNING_REPAIR_API_KEY or api_key).strip()
        model_name = self._model_name()

        payload = {
            "model": model_name,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                }
            ],
        }
        if invocation_options is not None:
            if any(
                value is not None
                for value in (
                    invocation_options.temperature,
                    invocation_options.reasoning_enabled,
                )
            ):
                raise UnsupportedCapabilityError(
                    "OpenAI Responses repair invocation does not support the requested chat controls."
                )
            if invocation_options.max_output_tokens is not None:
                payload["max_output_tokens"] = invocation_options.max_output_tokens
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        trace_input = build_text_trace_payload(prompt)

        with start_langfuse_observation(
            name="openai-responses-request",
            as_type="generation",
            input=trace_input,
            metadata={
                "backend": self.backend_descriptor.name,
                "source_brain": source_brain,
                "session_prefix": session_prefix,
                "session_id": self.session_id,
                "task_id": self.task_id,
            },
            model=model_name,
        ) as observation:
            try:
                effective_timeout = int(
                    invocation_options.timeout_seconds
                    if invocation_options is not None
                    and invocation_options.timeout_seconds is not None
                    else timeout_seconds
                )
                transport_timeout = (
                    effective_timeout
                    if invocation_options is not None
                    else effective_timeout + 30
                )
                lease = admit_provider_request(
                    self.db,
                    identity=getattr(self, "workflow_identity", None),
                    stage=session_prefix,
                    runtime_role=str(self.backend_role or "legacy"),
                    timeout_seconds=effective_timeout,
                    task_execution_id=getattr(self, "task_execution_id", None),
                )
                if lease.timeout_seconds is not None:
                    effective_timeout = lease.timeout_seconds
                    transport_timeout = effective_timeout
                async with httpx.AsyncClient(timeout=transport_timeout) as client:
                    response = await client.post(
                        f"{base_url}/responses",
                        headers=headers,
                        json=payload,
                    )
            except httpx.TimeoutException as exc:
                lease.finish(
                    ReservationStatus.TIMED_OUT, outcome_code="provider_timeout"
                )
                update_langfuse_observation(
                    observation,
                    level="ERROR",
                    status_message=f"timed out after {effective_timeout}s",
                    output={"status": "failed", "reason": "timeout"},
                )
                error = AgentRuntimeError(
                    f"OpenAI Responses request timed out after {effective_timeout}s."
                )
                error.runtime_diagnostics = {
                    "timed_out": True,
                    "timeout_boundary": "runtime_invocation",
                    "timeout_seconds": effective_timeout,
                }
                raise error from exc
            except asyncio.CancelledError:
                lease.finish(
                    ReservationStatus.CANCELLED, outcome_code="cancelled_locally"
                )
                raise
            except httpx.HTTPError as exc:
                lease.finish(ReservationStatus.FAILED, outcome_code="transport_failed")
                update_langfuse_observation(
                    observation,
                    level="ERROR",
                    status_message=str(exc)[:500],
                    output={"status": "failed", "reason": "http_error"},
                )
                error = AgentRuntimeError(f"OpenAI Responses request failed: {exc}")
                error.runtime_diagnostics = {
                    "timed_out": False,
                    "timeout_boundary": "runtime_invocation",
                }
                raise error from exc

            body = response.json()
            if response.status_code >= 400:
                lease.finish(
                    ReservationStatus.FAILED, outcome_code="provider_http_failure"
                )
                error = body.get("error") if isinstance(body, dict) else None
                message = (
                    error.get("message")
                    if isinstance(error, dict)
                    else f"OpenAI Responses returned HTTP {response.status_code}"
                )
                update_langfuse_observation(
                    observation,
                    level="ERROR",
                    status_message=message[:500],
                    output={"status": "failed", "http_status": response.status_code},
                )
                error = AgentRuntimeError(message)
                error.runtime_diagnostics = {
                    "timed_out": False,
                    "timeout_boundary": "provider_response",
                    "http_status": response.status_code,
                }
                raise error

            try:
                output_text = _extract_output_text(body)
            except Exception:
                lease.finish(
                    ReservationStatus.FAILED, outcome_code="invalid_provider_output"
                )
                raise
            usage = body.get("usage") if isinstance(body, dict) else None
            usage_details = None
            if isinstance(usage, dict):
                usage_details = {
                    key: int(value)
                    for key, value in (
                        ("input", usage.get("input_tokens")),
                        ("output", usage.get("output_tokens")),
                    )
                    if isinstance(value, int)
                }
            update_langfuse_observation(
                observation,
                output=build_text_trace_payload(output_text),
                metadata={
                    "response_id": body.get("id"),
                    "backend": self.backend_descriptor.name,
                },
                usage_details=usage_details,
            )
            lease.finish(ReservationStatus.COMPLETED, outcome_code="provider_completed")
            return {
                "status": "completed",
                "output": output_text,
                "response_id": body.get("id"),
                "backend": self.backend_descriptor.name,
                "model_family": model_name,
                "usage": usage,
                "role": self.backend_role,
                "runtime_configuration": (
                    self.runtime_configuration.to_dict()
                    if self.runtime_configuration is not None
                    else None
                ),
            }

    def _model_name(self) -> str:
        if self.runtime_configuration and self.runtime_configuration.model_family:
            return self.runtime_configuration.model_family
        # Stage A migration fallback for legacy unscoped/direct adapter calls.
        role_model = ""
        if self.backend_role == "planning":
            role_model = settings.PLANNER_MODEL
        elif self.backend_role == "debug_repair":
            role_model = settings.DEBUG_REPAIR_MODEL
        elif self.backend_role == "execution":
            role_model = settings.EXECUTION_MODEL
        return (
            str(role_model or "").strip()
            or get_effective_agent_model_family(
                settings.AGENT_MODEL, db=self.db
            ).strip()
            or self.backend_descriptor.default_model_family
        )

    async def pause_session(self) -> None:
        raise UnsupportedCapabilityError(
            "Backend 'openai_responses_api' does not support checkpoint pause."
        )

    async def resume_session(self, checkpoint_name: Optional[str] = None) -> str:
        raise UnsupportedCapabilityError(
            "Backend 'openai_responses_api' does not support checkpoint resume."
        )

    async def stop_session(self) -> None:
        raise UnsupportedCapabilityError(
            "Backend 'openai_responses_api' does not support remote stop."
        )

    async def get_session_context(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "task_id": self.task_id,
            "session_key": self.response_session_key,
            "backend": self.backend_descriptor.name,
        }

    def get_backend_metadata(self) -> dict[str, Any]:
        model_family = self._model_name()
        adaptation_profile = self._adaptation_profile(model_family)
        payload = {
            "backend": self.backend_descriptor.name,
            "display_name": self.backend_descriptor.display_name,
            "implementation": self.backend_descriptor.implementation,
            "model_family": model_family,
            "adaptation_profile": adaptation_profile.name,
            "agent_interface": self.describe_interface().to_dict(),
            "capabilities": self.backend_descriptor.capabilities.to_dict(),
        }
        if self.runtime_configuration is not None:
            payload["role"] = self.backend_role
            payload["runtime_configuration"] = self.runtime_configuration.to_dict()
        return payload

    def describe_interface(self) -> AgentInterfaceDescriptor:
        model_family = self._model_name()
        profile = self._adaptation_profile(model_family)
        return AgentInterfaceDescriptor(
            backend=self.backend_descriptor.name,
            model_family=model_family,
            planning_prompt_template="assemble_planning_prompt",
            execution_prompt_template="assemble_execution_prompt",
            prompt_dialect=profile.prompt_dialect,
            tool_capability_map={
                "shell": False,
                "filesystem": False,
                "checkpoint_resume": False,
                "streaming": bool(
                    self.backend_descriptor.capabilities.supports_streaming
                ),
            },
            tool_shape=profile.tool_shape,
            preferred_retry_strategy=RetryStrategy(
                planning="structured_retry",
                execution="unsupported",
                completion="structured_retry",
            ),
            context_window_policy=ContextWindowPolicy(
                max_input_tokens=self.backend_descriptor.capabilities.max_context_tokens,
                overflow_strategy="summarize_and_retry",
                compaction_strategy=profile.context_window_policy,
            ),
        )

    def reports_context_overflow(self, result: Optional[dict[str, Any]]) -> bool:
        if not result:
            return False
        for key in ("error", "output"):
            value = result.get(key)
            if isinstance(value, str):
                lowered = value.lower()
                if "context" in lowered and (
                    "exceed" in lowered or "too long" in lowered or "maximum" in lowered
                ):
                    return True
        return False

    def _adaptation_profile(self, model_family: str):
        if self.runtime_configuration and self.runtime_configuration.adaptation_profile:
            return get_adaptation_profile(self.runtime_configuration.adaptation_profile)
        # Stage A migration fallback for legacy unscoped/direct adapter calls.
        return resolve_adaptation_profile(
            backend=self.backend_descriptor.name,
            model_family=model_family,
        )


def _extract_output_text(payload: dict[str, Any]) -> str:
    output_text = payload.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text

    output = payload.get("output")
    if isinstance(output, list):
        text_parts: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if isinstance(text, str) and text:
                    text_parts.append(text)
        if text_parts:
            return "".join(text_parts)

    raise AgentRuntimeError("OpenAI Responses returned no text output.")


def create_runtime(
    db: Session,
    session_id: Optional[int],
    task_id: Optional[int] = None,
    *,
    use_demo_mode: Optional[bool] = None,
    runtime_configuration: RuntimeConfiguration | None = None,
) -> OpenAIResponsesRuntime:
    """Instantiate the OpenAI Responses backend runtime."""

    return OpenAIResponsesRuntime(
        db,
        session_id,
        task_id,
        use_demo_mode=use_demo_mode,
        runtime_configuration=runtime_configuration,
    )
