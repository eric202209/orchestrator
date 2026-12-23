"""OpenAI-compatible chat-completions runtime adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from dataclasses import replace
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.interfaces import (
    AgentInterfaceDescriptor,
    AgentRuntimeError,
    ContextWindowPolicy,
    RetryStrategy,
    UnsupportedCapabilityError,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.execution.workflow_lifecycle import (
    ReservationStatus,
    WorkflowResourceExhausted,
    admit_provider_request,
    enforcement_enabled,
    require_provider_input_bound,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    InferenceRoutingPolicy,
    RuntimeConfiguration,
)
from app.services.agents.single_model_deployment import (
    canonical_generation_api_key,
    canonical_generation_base_url,
    low_resource_single_model_enabled,
)
from app.services.model_adaptation import (
    get_adaptation_profile,
    resolve_adaptation_profile,
)
from app.services.orchestration.planning.discovery_contract_capture import (
    DiscoveryContractCapture,
)
from app.services.observability.planning_provider_evidence import (
    PlanningRepairResponseEvidence,
    inspect_chat_completion_response,
    task_execution_attempt_number,
)


_STEP_SYSTEM = """You are a precise software development assistant.
Execute the given step exactly as described.
Output the result clearly. Wrap code in appropriate fences.
Do NOT invent steps that were not requested."""

_GENERIC_SYSTEM = """You are a helpful AI assistant integrated into a development orchestrator.
Answer concisely and accurately."""

# ROUTE1-D1: role ownership -- not diagnostic prose -- decides which system
# contract an execute_task() invocation receives.
_PLANNING_ROLE = BackendRole.PLANNING.value
_OFFICIAL_OPENAI_HOSTNAME = "api.openai.com"
_DEBUG_REPAIR_ROLE = BackendRole.DEBUG_REPAIR.value
_STEP_SHAPED_ROLES = frozenset(
    {
        BackendRole.EXECUTION.value,
        BackendRole.REPAIR.value,
        BackendRole.DEBUG_REPAIR.value,
        BackendRole.COMPLETION_REPAIR.value,
    }
)
_ENFORCED_ROLE_OUTPUT_TOKEN_BOUNDS = {
    BackendRole.PLANNING.value: 4096,
    BackendRole.EXECUTION.value: 2048,
    BackendRole.REPAIR.value: 2048,
    BackendRole.DEBUG_REPAIR.value: 2048,
    BackendRole.COMPLETION_REPAIR.value: 2048,
}


def _safe_endpoint_identity(value: str) -> str:
    """Return endpoint routing identity without userinfo, query, or fragments."""

    try:
        parsed = urlsplit(str(value or ""))
        if not parsed.scheme or not parsed.hostname:
            return "unresolved"
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        path = parsed.path if parsed.path in {"", "/", "/v1", "/api"} else "/[redacted]"
        return f"{parsed.scheme}://{host}{port}{path}"
    except (TypeError, ValueError):
        return "unresolved"


def _normalize_chat_content_value(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "output_text", "content"):
            extracted = _normalize_chat_content_value(value.get(key))
            if extracted:
                return extracted
        return ""
    if isinstance(value, list):
        return "".join(_normalize_chat_content_value(item) for item in value)
    return ""


def _strip_thinking(text: Any) -> str:
    normalized = _normalize_chat_content_value(text)
    return re.sub(r"<think>.*?</think>", "", normalized, flags=re.DOTALL).strip()


def _official_openai_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Express a chat request in parameters the official OpenAI endpoint takes.

    The thinking flags and ``repeat_penalty`` belong to local model servers;
    OpenAI's reasoning models also refuse ``max_tokens`` and ``temperature``.
    Messages, model, response format and the output limit are unchanged.
    """

    local_only = {
        "think",
        "enable_thinking",
        "chat_template_kwargs",
        "num_ctx",
        "repeat_penalty",
    }
    translated = {
        key: value
        for key, value in payload.items()
        if key not in local_only | {"max_tokens", "temperature"}
    }
    if "max_tokens" in payload:
        translated["max_completion_tokens"] = payload["max_tokens"]
    if payload.get("think") is False:
        translated["reasoning_effort"] = "low"
    translated["store"] = False
    return translated


def _known_local_reasoning_route(model_family: str) -> bool:
    """Return whether the existing model identity establishes local controls."""

    return str(model_family or "").strip().lower().startswith("qwen")


_PROVIDER_ERROR_MAX_CHARS = 500
_PROVIDER_ERROR_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
)


def _bounded_provider_error_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    for pattern in _PROVIDER_ERROR_SECRET_PATTERNS:
        text = pattern.sub(
            lambda match: (
                f"{match.group(1)}<redacted>" if match.lastindex else "<redacted>"
            ),
            text,
        )
    return text[:_PROVIDER_ERROR_MAX_CHARS]


def _provider_error_details(body: Any) -> dict[str, Any]:
    error = body.get("error") if isinstance(body, Mapping) else None
    if not isinstance(error, Mapping):
        return {}
    return {
        "provider_error_type": _bounded_provider_error_text(error.get("type")),
        "provider_error_code": _bounded_provider_error_text(error.get("code")),
        "provider_error_parameter": _bounded_provider_error_text(
            error.get("param") or error.get("parameter")
        ),
        "provider_error_message": _bounded_provider_error_text(error.get("message")),
    }


def _classify_provider_http_error(
    status_code: int, details: Mapping[str, Any]
) -> str | None:
    """Classify only typed provider outcomes; unknown 4xx remains observable."""

    error_type = str(details.get("provider_error_type") or "").lower()
    error_code = str(details.get("provider_error_code") or "").lower()
    parameter = str(details.get("provider_error_parameter") or "").lower()
    message = str(details.get("provider_error_message") or "").lower()
    if status_code in {401, 403} or error_code in {
        "invalid_api_key",
        "authentication_error",
        "permission_denied",
    }:
        return "provider_authentication_failed"
    if status_code == 429 or error_code in {"rate_limit_exceeded", "rate_limited"}:
        return "provider_rate_limited"
    if (
        error_code
        in {
            "context_length_exceeded",
            "max_tokens_exceeded",
            "context_window_exceeded",
        }
        or "context window" in message
    ):
        return "provider_context_insufficient"
    if 400 <= status_code < 500 and (
        error_type == "invalid_request_error"
        or error_code in {"invalid_parameter", "invalid_value", "unsupported_parameter"}
        or bool(parameter)
        or any(marker in message for marker in ("unsupported", "invalid parameter"))
    ):
        return "provider_request_contract_rejected"
    return None


def _structured_response_format(schema: dict[str, Any]) -> dict[str, Any]:
    """Translate the semantic schema into the standard JSON-schema shape."""

    return {
        "type": "json_schema",
        "json_schema": {
            "name": "discovery_action",
            "strict": True,
            "schema": schema,
        },
    }


def _response_shape_observability(body: Any, content: str) -> dict[str, Any]:
    """Return bounded response-envelope shape metadata without content."""

    raw_type = type(body).__name__
    try:
        raw_length = len(json.dumps(body, ensure_ascii=True, sort_keys=True))
    except (TypeError, ValueError):
        raw_length = len(str(body or ""))
    top_level_keys = (
        sorted(str(key) for key in body)[:20] if isinstance(body, dict) else []
    )
    nested_candidate_keys: dict[str, list[str]] = {}
    choices = body.get("choices") if isinstance(body, dict) else None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        nested_candidate_keys["choices[0]"] = sorted(
            str(key) for key in choices[0].keys()
        )[:20]
        message = choices[0].get("message")
        if isinstance(message, dict):
            nested_candidate_keys["choices[0].message"] = sorted(
                str(key) for key in message.keys()
            )[:20]
            message_content = message.get("content")
            if isinstance(message_content, list):
                nested_candidate_keys["choices[0].message.content[0]"] = (
                    sorted(str(key) for key in message_content[0].keys())[:20]
                    if message_content and isinstance(message_content[0], dict)
                    else []
                )
            content_type = type(message_content).__name__
        else:
            content_type = "missing"
    else:
        content_type = "missing"
    if isinstance(choices, list) and choices:
        branch = (
            "choices_message_content_list"
            if content_type == "list"
            else (
                "choices_message_content_string"
                if content_type == "str"
                else "choices_message_content_unsupported"
            )
        )
    else:
        branch = "unsupported_top_level_shape"
    return {
        "provider_classification": "openai_chat_completions",
        "raw_response_type": raw_type,
        "raw_response_length": raw_length,
        "raw_top_level_json_type": raw_type,
        "raw_top_level_keys": top_level_keys,
        "raw_nested_candidate_keys": nested_candidate_keys,
        "content_type": content_type,
        "normalization_branch": branch,
        "normalized_response_type": type(content).__name__,
        "normalized_response_length": len(content or ""),
    }


def _provider_bound_prompt_diagnostics(
    prompt: str, *, invocation_kind: str
) -> dict[str, Any]:
    prompt_text = prompt or ""
    return {
        "prompt_stage": "P6_PROVIDER_BOUND_PROMPT",
        "provider_bound_prompt_sha256_12": hashlib.sha256(
            prompt_text.encode("utf-8")
        ).hexdigest()[:12],
        "provider_bound_prompt_chars": len(prompt_text),
        "provider_bound_prompt_token_estimate": (len(prompt_text) + 3) // 4,
        "provider_bound_prompt_token_estimator": "ceil_chars_div_4",
        "provider_invocation_kind": invocation_kind,
        "provider_invocation_started": False,
        "provider_response_received": False,
    }


class OpenAIChatCompletionsRuntime:
    """Runtime adapter for OpenAI-compatible /chat/completions endpoints."""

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
        self._approved_runtime_configuration = runtime_configuration
        backend_name = (
            runtime_configuration.backend_name
            if runtime_configuration
            else "openai_chat_completions"
        )
        self.backend_descriptor = get_backend_descriptor(backend_name)
        self.backend_role: Optional[str] = (
            runtime_configuration.role.value if runtime_configuration else None
        )
        self.response_session_key = (
            f"openai-chat:session:{task_id or session_id or int(time.time())}"
        )

    @property
    def _base_url(self) -> str:
        if low_resource_single_model_enabled():
            return canonical_generation_base_url(self.backend_descriptor.name)
        if self.backend_role in {
            "repair",
            "debug_repair",
            "completion_repair",
        }:
            if self.backend_role == "debug_repair":
                role_url = (
                    settings.DEBUG_REPAIR_BASE_URL or settings.PLANNING_REPAIR_BASE_URL
                )
            else:
                role_url = settings.PLANNING_REPAIR_BASE_URL
            if role_url:
                return role_url.rstrip("/")
        if self.backend_role == _PLANNING_ROLE:
            return self._planning_base_url()
        return (
            settings.OPENAI_CHAT_COMPLETIONS_BASE_URL
            or settings.OPENAI_BASE_URL
            or "http://localhost:8001/v1"
        ).rstrip("/")

    def _api_key(self) -> str:
        if low_resource_single_model_enabled():
            return canonical_generation_api_key(self.backend_descriptor.name)
        if self.backend_role in {
            "repair",
            "debug_repair",
            "completion_repair",
        }:
            if self.backend_role == "debug_repair":
                role_key = (
                    settings.DEBUG_REPAIR_API_KEY or settings.PLANNING_REPAIR_API_KEY
                )
            else:
                role_key = settings.PLANNING_REPAIR_API_KEY
            if role_key:
                return role_key.strip()
        if self.backend_role == _PLANNING_ROLE:
            return self._planning_api_key()
        explicit_key = (settings.OPENAI_CHAT_COMPLETIONS_API_KEY or "").strip()
        if explicit_key:
            return explicit_key
        # P46B-01-R2: the public OPENAI_API_KEY belongs to the official OpenAI
        # endpoint only. A local or custom gateway without its own credential
        # is unauthenticated, never sent the public key.
        if urlsplit(self._base_url).hostname == _OFFICIAL_OPENAI_HOSTNAME:
            return (settings.OPENAI_API_KEY or "").strip()
        return ""

    def _planning_base_url(self) -> str:
        """Resolve the planning role's own direct endpoint (ROUTE1-D2).

        The planning role must never fall through to the generic ``OPENAI_*``
        settings: a populated ``OPENAI_API_KEY`` would otherwise silently
        address the public OpenAI API. ``PLANNING_DIRECT_BASE_URL`` is the
        existing planning-owned direct endpoint field -- already used by the
        Protocol v2 direct planning provider with the same
        ``<base>/chat/completions`` shape -- so it is reused here instead of
        introducing a second planning endpoint setting or borrowing a repair
        setting.
        """

        base_url = str(getattr(settings, "PLANNING_DIRECT_BASE_URL", "") or "").strip()
        if not base_url:
            raise AgentRuntimeError(
                "Planning role backend 'openai_chat_completions' requires "
                "PLANNING_DIRECT_BASE_URL; refusing to fall back to the generic "
                "OpenAI endpoint."
            )
        return base_url.rstrip("/")

    def _planning_api_key(self) -> str:
        """Return the planning-owned key only; never the generic OpenAI key.

        An empty value is valid -- local gateways accept unauthenticated
        requests -- and must not re-enable the generic fallback.
        """

        return str(getattr(settings, "PLANNING_DIRECT_API_KEY", "") or "").strip()

    def _invocation_base_url(self, options: RuntimeInvocationOptions | None) -> str:
        if low_resource_single_model_enabled():
            return canonical_generation_base_url(self.backend_descriptor.name)
        if options is not None and self.backend_role in {
            "repair",
            "debug_repair",
            "completion_repair",
        }:
            if self.backend_role == "debug_repair":
                legacy_url = (
                    settings.DEBUG_REPAIR_BASE_URL or settings.PLANNING_REPAIR_BASE_URL
                )
            else:
                legacy_url = settings.PLANNING_REPAIR_BASE_URL
            if legacy_url:
                return legacy_url.rstrip("/")
        return self._base_url

    def _invocation_api_key(self, options: RuntimeInvocationOptions | None) -> str:
        if low_resource_single_model_enabled():
            return canonical_generation_api_key(self.backend_descriptor.name)
        if options is not None and self.backend_role in {
            "repair",
            "debug_repair",
            "completion_repair",
        }:
            if self.backend_role == "debug_repair":
                legacy_key = (
                    settings.DEBUG_REPAIR_API_KEY or settings.PLANNING_REPAIR_API_KEY
                )
            else:
                legacy_key = settings.PLANNING_REPAIR_API_KEY
            if legacy_key:
                return legacy_key.strip()
        return self._api_key()

    def _model_name(self) -> str:
        if self.runtime_configuration and self.runtime_configuration.model_family:
            return self.runtime_configuration.model_family
        # Stage A migration fallback for legacy unscoped/direct adapter calls.
        if self.backend_role == "planning" and settings.PLANNER_MODEL:
            return settings.PLANNER_MODEL
        return (
            settings.OPENAI_CHAT_COMPLETIONS_MODEL
            or settings.PLANNER_MODEL
            or settings.AGENT_MODEL
            or self.backend_descriptor.default_model_family
        ).strip()

    def _enforced_output_bound(
        self, invocation_options: RuntimeInvocationOptions | None
    ) -> int | None:
        """Enforced output bound of the role that owns this invocation.

        A runtime shared by behaviorally equivalent roles serves each under
        its own policy (P51-HARNESS-37); the role comes from the lifecycle's
        invocation contract, never from provider output.
        """

        if not enforcement_enabled():
            return None
        role = getattr(invocation_options, "output_policy_role", None)
        if role in _ENFORCED_ROLE_OUTPUT_TOKEN_BOUNDS:
            return _ENFORCED_ROLE_OUTPUT_TOKEN_BOUNDS[role]
        return _ENFORCED_ROLE_OUTPUT_TOKEN_BOUNDS.get(self.backend_role)

    async def _chat(
        self,
        *,
        system: str,
        user: str,
        timeout_seconds: int,
        invocation_options: RuntimeInvocationOptions | None = None,
        diagnostic_label: str | None = None,
        diagnostic_metadata: Any = None,
    ) -> str:
        output_bound = self._enforced_output_bound(invocation_options)
        if output_bound is not None:
            if invocation_options is None:
                invocation_options = RuntimeInvocationOptions(
                    max_output_tokens=output_bound,
                    system_prompt=system,
                )
            elif invocation_options.max_output_tokens is None:
                invocation_options = replace(
                    invocation_options,
                    max_output_tokens=output_bound,
                    system_prompt=invocation_options.system_prompt or system,
                )
            elif invocation_options.max_output_tokens > output_bound:
                invocation_options = replace(
                    invocation_options,
                    max_output_tokens=output_bound,
                    system_prompt=invocation_options.system_prompt or system,
                )
        request_id = uuid.uuid4().hex
        request_started_at = time.monotonic()
        provider_diagnostics = _provider_bound_prompt_diagnostics(
            user,
            invocation_kind=(
                f"{self.backend_role}_chat_completions"
                if self.backend_role
                else "openai_chat_completions"
            ),
        )
        if low_resource_single_model_enabled():
            configuration = self.runtime_configuration
            expected_endpoint = (
                canonical_generation_base_url(self.backend_descriptor.name)
                .strip()
                .rstrip("/")
            )
            configured_policy = getattr(
                configuration,
                "routing_policy",
                InferenceRoutingPolicy.ROLE_BASED,
            )
            configured_role = getattr(configuration, "role", None)
            configured_role = getattr(configured_role, "value", configured_role)
            identity_mismatches = []
            if configuration is None:
                identity_mismatches.append("runtime_configuration")
            if configured_policy is not InferenceRoutingPolicy.SINGLE_MODEL:
                identity_mismatches.append("routing_policy")
            if configured_role != self.backend_role:
                identity_mismatches.append("runtime_role")
            if (
                getattr(configuration, "backend_name", None)
                != self.backend_descriptor.name
            ):
                identity_mismatches.append("provider_adapter")
            if getattr(configuration, "provider_endpoint", None) != expected_endpoint:
                identity_mismatches.append("provider_endpoint")
            if getattr(configuration, "fallback_enabled", None) is not False:
                identity_mismatches.append("fallback_policy")
            approved_configuration = getattr(
                self, "_approved_runtime_configuration", None
            )
            if configuration is None or approved_configuration is None:
                identity_mismatches.append("approved_identity_unavailable")
            else:
                if configuration.model_family != approved_configuration.model_family:
                    identity_mismatches.append("model")
                if configuration.backend_name != approved_configuration.backend_name:
                    identity_mismatches.append("provider_adapter")
                if configuration.role != approved_configuration.role:
                    identity_mismatches.append("runtime_role")
                if (
                    configuration.provider_endpoint
                    != approved_configuration.provider_endpoint
                ):
                    identity_mismatches.append("provider_endpoint")
                if (
                    configuration.fallback_enabled
                    is not approved_configuration.fallback_enabled
                ):
                    identity_mismatches.append("fallback_policy")
                if (
                    configuration.routing_policy
                    is not approved_configuration.routing_policy
                ):
                    identity_mismatches.append("routing_policy")
            if identity_mismatches:
                error = AgentRuntimeError(
                    "Single-model provider dispatch rejected runtime identity mismatch: "
                    + ", ".join(identity_mismatches)
                    + "."
                )
                error.provider_failure_classification = "provider_configuration_invalid"
                error.runtime_diagnostics = {
                    **provider_diagnostics,
                    "request_id": request_id,
                    "logical_request_id": (
                        diagnostic_metadata.get("request_id")
                        if isinstance(diagnostic_metadata, dict)
                        else None
                    ),
                    "routing_policy": InferenceRoutingPolicy.SINGLE_MODEL.value,
                    "provider_adapter": self.backend_descriptor.name,
                    "identity_status": "mismatch_before_dispatch",
                    "identity_mismatch_fields": identity_mismatches,
                    "fallback_enabled": False,
                }
                raise error
        headers = {"Content-Type": "application/json"}
        api_key = self._invocation_api_key(invocation_options)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        exact_contract = invocation_options is not None
        request_base_url = self._invocation_base_url(invocation_options)
        official_endpoint = (
            urlsplit(f"{request_base_url}/chat/completions").hostname
            == _OFFICIAL_OPENAI_HOSTNAME
        )
        local_reasoning_route = _known_local_reasoning_route(self._model_name())
        if exact_contract:
            messages = [{"role": "user", "content": user}]
            if invocation_options.system_prompt is not None:
                messages.insert(
                    0, {"role": "system", "content": invocation_options.system_prompt}
                )
            payload = {
                "model": self._model_name(),
                "messages": messages,
                "temperature": float(
                    invocation_options.temperature
                    if invocation_options.temperature is not None
                    else settings.OPENAI_CHAT_COMPLETIONS_TEMPERATURE
                ),
                "stream": bool(invocation_options.stream or False),
            }
            if invocation_options.max_output_tokens is not None:
                payload["max_tokens"] = invocation_options.max_output_tokens
            if invocation_options.reasoning_enabled is False and (
                official_endpoint or local_reasoning_route
            ):
                payload.update(
                    {
                        "think": False,
                        "enable_thinking": False,
                        "chat_template_kwargs": {"enable_thinking": False},
                    }
                )
            configured_effort = str(
                getattr(settings, "OPENAI_CHAT_COMPLETIONS_REASONING_EFFORT", None)
                or ""
            ).strip()
            if (
                invocation_options.reasoning_enabled is False
                and configured_effort
                and not official_endpoint
            ):
                payload["reasoning_effort"] = configured_effort
            payload.update(dict(invocation_options.extra_provider_options or {}))
            if "chat_template_kwargs" in (
                invocation_options.extra_provider_options or {}
            ):
                payload["chat_template_kwargs"] = {
                    "enable_thinking": False,
                    **dict(
                        invocation_options.extra_provider_options[
                            "chat_template_kwargs"
                        ]
                    ),
                }
            if invocation_options.response_schema is not None:
                payload["response_format"] = _structured_response_format(
                    dict(invocation_options.response_schema)
                )
        else:
            payload = {
                "model": self._model_name(),
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": float(settings.OPENAI_CHAT_COMPLETIONS_TEMPERATURE),
                "stream": False,
            }
            if settings.OPENAI_CHAT_COMPLETIONS_TOP_P is not None:
                payload["top_p"] = float(settings.OPENAI_CHAT_COMPLETIONS_TOP_P)
            if settings.OPENAI_CHAT_COMPLETIONS_REPEAT_PENALTY is not None:
                payload["repeat_penalty"] = float(
                    settings.OPENAI_CHAT_COMPLETIONS_REPEAT_PENALTY
                )

        output_bound = self._enforced_output_bound(invocation_options)
        if output_bound is not None:
            for output_key in ("max_tokens", "max_completion_tokens"):
                configured_output = payload.get(output_key)
                if isinstance(configured_output, (int, float)):
                    payload[output_key] = min(int(configured_output), output_bound)

        effective_timeout = int(
            invocation_options.timeout_seconds
            if invocation_options is not None
            and invocation_options.timeout_seconds is not None
            else timeout_seconds
        )

        request_url = f"{request_base_url}" "/chat/completions"
        untransformed_payload = dict(payload)
        official_translation_applied = (
            urlsplit(request_url).hostname == _OFFICIAL_OPENAI_HOSTNAME
        )
        if official_translation_applied:
            payload = _official_openai_payload(payload)
        serialized_payload = json.dumps(
            payload, ensure_ascii=True, separators=(",", ":")
        ).encode("utf-8")
        require_provider_input_bound(
            serialized_payload,
            stage=(
                diagnostic_metadata.get("stage")
                if isinstance(diagnostic_metadata, dict)
                else diagnostic_label
            )
            or "provider_invocation",
            runtime_role=str(self.backend_role or "legacy"),
        )
        configured_policy = getattr(
            self.runtime_configuration,
            "routing_policy",
            InferenceRoutingPolicy.ROLE_BASED,
        )
        route_policy = getattr(configured_policy, "value", str(configured_policy))
        route_endpoint = (
            getattr(self.runtime_configuration, "provider_endpoint", None)
            if self.runtime_configuration is not None
            and getattr(self.runtime_configuration, "provider_endpoint", None)
            else self._invocation_base_url(invocation_options)
        )
        backend_descriptor = getattr(self, "backend_descriptor", None)
        provider_adapter = (
            getattr(backend_descriptor, "name", None)
            or getattr(self.runtime_configuration, "backend_name", None)
            or "openai_chat_completions"
        )
        provider_diagnostics.update(
            {
                "request_id": request_id,
                "task_id": getattr(self, "task_id", None),
                "task_execution_id": getattr(self, "task_execution_id", None),
                "logical_stage": (
                    diagnostic_metadata.get("stage")
                    if isinstance(diagnostic_metadata, dict)
                    else None
                )
                or diagnostic_label,
                "runtime_role": self.backend_role or "legacy",
                "routing_policy": route_policy,
                "provider_adapter": provider_adapter,
                "endpoint_identity": _safe_endpoint_identity(route_endpoint),
                "configured_model": self._model_name(),
                "capability_profile": (
                    getattr(self.runtime_configuration, "adaptation_profile", None)
                    if self.runtime_configuration is not None
                    else None
                ),
                "prompt_sha256": hashlib.sha256(
                    (system + "\0" + user).encode("utf-8")
                ).hexdigest(),
                "fallback_enabled": (
                    False
                    if route_policy == InferenceRoutingPolicy.SINGLE_MODEL.value
                    else None
                ),
                "completion_status": "started",
                "request_transformation_provenance": {
                    "official_translation_applied": official_translation_applied,
                    "pre_translation_keys": sorted(untransformed_payload),
                    "wire_keys": sorted(payload),
                    "pre_translation_response_format": bool(
                        untransformed_payload.get("response_format")
                    ),
                    "wire_response_format": bool(payload.get("response_format")),
                },
                "serialized_request_bytes": len(serialized_payload),
                "serialized_request_sha256": hashlib.sha256(
                    serialized_payload
                ).hexdigest(),
            }
        )
        capture = DiscoveryContractCapture.from_metadata(diagnostic_metadata)
        repair_response_evidence = None
        if (
            invocation_options is not None
            and invocation_options.provider_response_evidence_path
        ):
            evidence_execution_id = (
                diagnostic_metadata.get("task_execution_id")
                if isinstance(diagnostic_metadata, dict)
                else getattr(self, "task_execution_id", None)
            )
            evidence_attempt = (
                diagnostic_metadata.get("attempt")
                if isinstance(diagnostic_metadata, dict)
                else None
            )
            if not isinstance(evidence_attempt, int):
                evidence_attempt = task_execution_attempt_number(
                    getattr(self, "db", None), evidence_execution_id
                )
            repair_response_evidence = PlanningRepairResponseEvidence(
                invocation_options.provider_response_evidence_path,
                correlation_id=invocation_options.provider_response_evidence_correlation_id,
                backend=self.backend_descriptor.name,
                model=self._model_name(),
                role=self.backend_role,
                endpoint=request_url,
                logical_timeout_seconds=effective_timeout,
                transport_timeout_seconds=(
                    effective_timeout if exact_contract else effective_timeout + 30
                ),
                capture_scope={
                    _PLANNING_ROLE: "planning_generation",
                    _DEBUG_REPAIR_ROLE: "debug_repair",
                    BackendRole.COMPLETION_REPAIR.value: "completion_repair",
                }.get(
                    str(getattr(self.backend_role, "value", self.backend_role)),
                    "planning_repair",
                ),
            )
            repair_response_evidence.start(
                prompt=user,
                payload_keys=sorted(payload),
                wire_payload=payload,
                identity={
                    "project_id": (
                        (
                            diagnostic_metadata.get("project_id")
                            if isinstance(diagnostic_metadata, dict)
                            else None
                        )
                        or getattr(self, "project_id", None)
                    ),
                    "task_id": (
                        (
                            diagnostic_metadata.get("task_id")
                            if isinstance(diagnostic_metadata, dict)
                            else None
                        )
                        or getattr(self, "task_id", None)
                    ),
                    "session_id": (
                        (
                            diagnostic_metadata.get("session_id")
                            if isinstance(diagnostic_metadata, dict)
                            else None
                        )
                        or self.session_id
                    ),
                    "task_execution_id": evidence_execution_id,
                    "attempt": evidence_attempt,
                    "stage": (
                        diagnostic_metadata.get("stage")
                        if isinstance(diagnostic_metadata, dict)
                        else diagnostic_label
                    ),
                    "role": str(
                        getattr(self.backend_role, "value", self.backend_role) or ""
                    ),
                    "request_id": request_id,
                    "logical_request_id": (
                        diagnostic_metadata.get("request_id")
                        if isinstance(diagnostic_metadata, dict)
                        else None
                    ),
                },
                response_format=payload.get("response_format"),
            )
            provider_diagnostics["provider_response_evidence"] = (
                repair_response_evidence.diagnostics()
            )
        adaptation_profile = (
            self.runtime_configuration.adaptation_profile
            if self.runtime_configuration is not None
            else None
        )
        if not adaptation_profile:
            try:
                adaptation_profile = self._adaptation_profile(self._model_name()).name
            except Exception:
                adaptation_profile = None
        if capture is not None:
            capture.record_request(
                endpoint=request_url,
                model=str(payload.get("model") or ""),
                backend_role=self.backend_role,
                low_resource_single_model=low_resource_single_model_enabled(),
                diagnostic_label=diagnostic_label,
                user_prompt=user,
                system_message=system,
                body=payload,
                headers=headers,
                timeout_seconds=effective_timeout,
                adaptation_profile=adaptation_profile,
            )

        lease = admit_provider_request(
            getattr(self, "db", None),
            identity=getattr(self, "workflow_identity", None),
            stage=(
                diagnostic_metadata.get("stage")
                if isinstance(diagnostic_metadata, dict)
                else diagnostic_label
            )
            or "provider_invocation",
            runtime_role=str(self.backend_role or "legacy"),
            timeout_seconds=effective_timeout,
            task_execution_id=getattr(self, "task_execution_id", None),
        )
        provider_diagnostics["provider_reservation_uuid"] = lease.reservation_uuid
        if capture is not None:
            capture.record_provider_admission(reservation_uuid=lease.reservation_uuid)
        if lease.timeout_seconds is not None:
            effective_timeout = lease.timeout_seconds

        try:
            transport_timeout = (
                effective_timeout if exact_contract else effective_timeout + 30
            )
            provider_diagnostics.update(
                {
                    "configured_logical_timeout_seconds": effective_timeout,
                    "effective_logical_deadline_seconds": effective_timeout,
                    "effective_total_request_deadline_seconds": effective_timeout,
                    "total_request_deadline_enforced": True,
                    "effective_transport_timeout_seconds": transport_timeout,
                }
            )
            client_options: dict[str, Any] = {"timeout": transport_timeout}
            if repair_response_evidence is not None:

                async def _capture_serialized_request(request: Any) -> None:
                    repair_response_evidence.record_serialized_request(
                        request.content, request.headers
                    )

                client_options["event_hooks"] = {
                    "request": [_capture_serialized_request]
                }
            async with httpx.AsyncClient(**client_options) as client:
                provider_diagnostics["provider_invocation_started"] = True
                async with asyncio.timeout(effective_timeout):
                    response = await client.post(
                        request_url,
                        headers=headers,
                        json=payload,
                    )
                provider_diagnostics["provider_response_received"] = True
                response_body = getattr(response, "content", b"") or b""
                response_headers = getattr(response, "headers", {}) or {}
                if repair_response_evidence is not None:
                    repair_response_evidence.record_http_response(
                        status_code=getattr(response, "status_code", None),
                        content_type=response_headers.get("content-type"),
                        raw_body=response_body,
                    )
                if capture is not None:
                    capture.record_http_response(
                        status_code=response.status_code,
                        raw_body=response_body,
                        content_type=response_headers.get("content-type"),
                    )
                try:
                    body = response.json()
                except Exception as exc:
                    if capture is not None:
                        capture.record_response_decode_failure(str(exc))
                    raise
                observed_response = inspect_chat_completion_response(body)
                if capture is not None:
                    choices = body.get("choices") if isinstance(body, dict) else None
                    first_choice = (
                        choices[0]
                        if isinstance(choices, list)
                        and choices
                        and isinstance(choices[0], dict)
                        else {}
                    )
                    provider_error_details = _provider_error_details(body)
                    capture.record_response_metadata(
                        response_model=(
                            body.get("model") if isinstance(body, dict) else None
                        ),
                        finish_reason=(observed_response.get("finish_reason")),
                        usage=(body.get("usage") if isinstance(body, dict) else None),
                        provider_error=(
                            provider_error_details if provider_error_details else None
                        ),
                    )
                else:
                    provider_error_details = _provider_error_details(body)
                if repair_response_evidence is not None:
                    repair_response_evidence.record_envelope(
                        body,
                        request_correlation_id=(
                            response_headers.get("x-request-id")
                            or response_headers.get("request-id")
                        ),
                    )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    provider_classification = _classify_provider_http_error(
                        response.status_code, provider_error_details
                    )
                    lease.finish(
                        ReservationStatus.FAILED,
                        outcome_code=(
                            provider_classification or "provider_http_failure"
                        ),
                    )
                    provider_diagnostics.update(
                        {
                            **provider_error_details,
                            "provider_http_status": response.status_code,
                            "provider_failure_classification": provider_classification,
                            "completion_status": (
                                "provider_request_rejected"
                                if provider_classification
                                == "provider_request_contract_rejected"
                                else "provider_http_failed"
                            ),
                            "request_duration_seconds": round(
                                time.monotonic() - request_started_at, 3
                            ),
                        }
                    )
                    if repair_response_evidence is not None:
                        repair_response_evidence.fail(
                            exc,
                            response_received=True,
                        )
                        provider_diagnostics["provider_response_evidence"] = (
                            repair_response_evidence.diagnostics()
                        )
                    error = AgentRuntimeError(
                        "OpenAI-compatible provider HTTP "
                        f"{response.status_code}: "
                        f"{provider_error_details.get('provider_error_message') or str(exc)[:500]}"
                    )
                    if provider_classification is not None:
                        error.provider_failure_classification = provider_classification
                    if provider_classification in {
                        "provider_authentication_failed",
                        "provider_context_insufficient",
                    }:
                        error.code = provider_classification
                    error.runtime_diagnostics = {
                        **provider_diagnostics,
                        "timed_out": False,
                        "timeout_boundary": "runtime_invocation",
                        "timeout_seconds": effective_timeout,
                    }
                    error._provider_lease_finished = True
                    raise error from exc
                response_model = (
                    str(body.get("model") or "").strip()
                    if isinstance(body, dict)
                    else ""
                )
                provider_diagnostics.update(
                    {
                        "provider_response_id": (
                            str(body.get("id") or "") if isinstance(body, dict) else ""
                        ),
                        "provider_response_model": response_model or None,
                        "finish_reason": observed_response["finish_reason"],
                        "response_outcome_classification": observed_response.get(
                            "termination_classification", "provider_completed"
                        ),
                        "reasoning_only_exhaustion": observed_response.get(
                            "reasoning_only_exhaustion", False
                        ),
                        "provider_response_sha256": hashlib.sha256(
                            response_body
                        ).hexdigest(),
                        "provider_request_correlation_id": (
                            response_headers.get("x-request-id")
                            or response_headers.get("request-id")
                        ),
                        "request_duration_seconds": round(
                            time.monotonic() - request_started_at, 3
                        ),
                    }
                )
                if low_resource_single_model_enabled():
                    identity_matches = response_model == self._model_name()
                    provider_diagnostics["model_identity_status"] = (
                        "response_alias_match"
                        if identity_matches
                        else "response_alias_mismatch_or_missing"
                    )
                    if not identity_matches:
                        error = AgentRuntimeError(
                            "Single-model provider response identity did not match "
                            "the configured model alias."
                        )
                        error.provider_failure_classification = (
                            "provider_model_unavailable"
                        )
                        error.runtime_diagnostics = {
                            **provider_diagnostics,
                            "completion_status": "failed",
                        }
                        raise error
                raw_message_content = _raw_chat_completion_content(body)
                if capture is not None:
                    capture.record_message_content(raw_message_content)
                try:
                    content = _extract_chat_completion_content(body)
                except Exception as exc:
                    provider_diagnostics["response_outcome_classification"] = (
                        "ordinary_malformed_output"
                    )
                    provider_diagnostics["reasoning_only_exhaustion"] = False
                    if capture is not None:
                        capture.record_error(
                            layer="content_extraction", reason=str(exc)
                        )
                    raise
                if capture is not None:
                    capture.record_extracted_content(content)
                    capture.record_normalized_content(
                        _normalize_chat_content_value(raw_message_content)
                    )
                if repair_response_evidence is not None:
                    planner_visible_content = (
                        content if exact_contract else _strip_thinking(content)
                    )
                    repair_response_evidence.record_content_stages(
                        assistant_content=raw_message_content,
                        extracted_content=content,
                        adapter_normalized_content=content,
                        planner_visible_content=planner_visible_content,
                        transformed=(planner_visible_content != content),
                        classification=(
                            "unchanged_exact_contract"
                            if planner_visible_content == content
                            else "thinking_removed_before_planner"
                        ),
                    )
        except (httpx.TimeoutException, TimeoutError) as exc:
            lease.finish(ReservationStatus.TIMED_OUT, outcome_code="provider_timeout")
            provider_diagnostics.update(
                {
                    "request_duration_seconds": round(
                        time.monotonic() - request_started_at, 3
                    ),
                    "completion_status": "timed_out",
                }
            )
            if repair_response_evidence is not None:
                repair_response_evidence.fail(
                    exc,
                    response_received=bool(
                        provider_diagnostics.get("provider_response_received")
                    ),
                )
                provider_diagnostics["provider_response_evidence"] = (
                    repair_response_evidence.diagnostics()
                )
            total_deadline = isinstance(exc, TimeoutError) and not isinstance(
                exc, httpx.TimeoutException
            )
            timeout_description = (
                "total request deadline" if total_deadline else "logical deadline"
            )
            error = AgentRuntimeError(
                f"OpenAI-compatible chat request timed out after {effective_timeout:g}s "
                f"({timeout_description}; transport timeout {transport_timeout:g}s)."
            )
            error.provider_failure_classification = "provider_timeout"
            error.runtime_diagnostics = {
                **provider_diagnostics,
                "timed_out": True,
                "timeout_boundary": (
                    "runtime_invocation_total_deadline"
                    if total_deadline
                    else "runtime_invocation"
                ),
                "timeout_seconds": effective_timeout,
            }
            raise error from exc
        except asyncio.CancelledError as exc:
            lease.finish(ReservationStatus.CANCELLED, outcome_code="cancelled_locally")
            provider_diagnostics.update(
                {
                    "request_duration_seconds": round(
                        time.monotonic() - request_started_at, 3
                    ),
                    "completion_status": "cancelled_locally",
                    "remote_cancellation_verified": False,
                }
            )
            if repair_response_evidence is not None:
                repair_response_evidence.fail(
                    exc,
                    response_received=bool(
                        provider_diagnostics.get("provider_response_received")
                    ),
                )
                provider_diagnostics["provider_response_evidence"] = (
                    repair_response_evidence.diagnostics()
                )
            provider_diagnostics["caller_cancellation_observed"] = True
            raise
        except httpx.HTTPError as exc:
            lease.finish(ReservationStatus.FAILED, outcome_code="transport_failed")
            provider_diagnostics.update(
                {
                    "request_duration_seconds": round(
                        time.monotonic() - request_started_at, 3
                    ),
                    "completion_status": "transport_failed",
                }
            )
            if repair_response_evidence is not None:
                repair_response_evidence.fail(
                    exc,
                    response_received=bool(
                        provider_diagnostics.get("provider_response_received")
                    ),
                )
                provider_diagnostics["provider_response_evidence"] = (
                    repair_response_evidence.diagnostics()
                )
            error = AgentRuntimeError(f"OpenAI-compatible chat request failed: {exc}")
            error.runtime_diagnostics = {
                **provider_diagnostics,
                "timed_out": False,
                "timeout_boundary": "runtime_invocation",
                "timeout_seconds": effective_timeout,
            }
            raise error from exc
        except Exception as exc:
            if isinstance(exc, WorkflowResourceExhausted):
                raise
            if getattr(exc, "_provider_lease_finished", False):
                raise
            lease.finish(ReservationStatus.FAILED, outcome_code=type(exc).__name__)
            provider_diagnostics.update(
                {
                    "request_duration_seconds": round(
                        time.monotonic() - request_started_at, 3
                    ),
                    "completion_status": "failed",
                }
            )
            if repair_response_evidence is not None:
                repair_response_evidence.fail(
                    exc,
                    response_received=bool(
                        provider_diagnostics.get("provider_response_received")
                    ),
                )
                provider_diagnostics["provider_response_evidence"] = (
                    repair_response_evidence.diagnostics()
                )
            setattr(
                exc,
                "runtime_diagnostics",
                {
                    **provider_diagnostics,
                    "timed_out": False,
                    "timeout_boundary": "runtime_invocation",
                    "timeout_seconds": effective_timeout,
                },
            )
            raise

        if repair_response_evidence is not None:
            repair_response_evidence.complete()
            provider_diagnostics["provider_response_evidence"] = (
                repair_response_evidence.diagnostics()
            )
        self._last_response_shape_observability = _response_shape_observability(
            body, content
        )
        self._last_runtime_diagnostics = {
            **provider_diagnostics,
            "completion_status": "completed",
            "provider_response_observability": dict(
                self._last_response_shape_observability
            ),
        }
        lease.finish(ReservationStatus.COMPLETED, outcome_code="provider_completed")
        return content if exact_contract else _strip_thinking(content)

    async def create_session(
        self, task_description: str, context: Optional[dict[str, Any]] = None
    ) -> str:
        return self.response_session_key

    def _execute_task_system_prompt(
        self,
        diagnostic_label: Optional[str],
        diagnostic_metadata: Optional[dict[str, Any]],
        invocation_options: RuntimeInvocationOptions | None = None,
    ) -> str:
        """Select the system contract from role ownership (ROUTE1-D1).

        The previous rule was ``diagnostic_label.endswith("PLANNING")``, which
        made diagnostic prose the routing authority. ``PLANNING_DISCOVERY`` --
        the label ``run_discovery_stage()`` sends -- is the one planning-family
        label that fails that suffix test, so a direct-routed Discovery call
        received the step contract in direct contradiction of the discovery
        prompt ("Return exactly one JSON object and no prose").

        The planning role owns a reasoning contract for *every* one of its
        invocations. Execution and the three repair roles keep the step
        contract they already use on this entrypoint: ``execute_task()`` is
        reached by repair only to repair step-shaped output
        (``step_support.py``, ``execution_loop.py``), while reasoning-shaped
        bounded Debug Repair uses ``execute_task()`` for the established
        execution contract, while reasoning-shaped repair goes through
        ``invoke_prompt()``, which is unconditionally generic. Role-less
        legacy callers keep the historical label heuristic.
        """

        if self.backend_role == _PLANNING_ROLE:
            return _GENERIC_SYSTEM
        structured_response = False
        if isinstance(diagnostic_metadata, dict):
            structured_response = str(
                diagnostic_metadata.get("response_mode") or ""
            ).strip().lower() == "structured_json" or bool(
                diagnostic_metadata.get("planning_attempt")
            )
        if invocation_options is not None:
            structured_response = structured_response or bool(
                invocation_options.response_schema
                or dict(invocation_options.extra_provider_options or {}).get(
                    "response_format"
                )
            )
        if self.backend_role in _STEP_SHAPED_ROLES:
            if structured_response:
                return _GENERIC_SYSTEM
            return _STEP_SYSTEM
        planning = str(diagnostic_label or "").upper().endswith("PLANNING")
        if isinstance(diagnostic_metadata, dict):
            planning = planning or bool(diagnostic_metadata.get("planning_attempt"))
        return _GENERIC_SYSTEM if planning else _STEP_SYSTEM

    async def execute_task(
        self,
        prompt: str,
        timeout_seconds: int = 300,
        log_callback: Any = None,
        *,
        diagnostic_label: Optional[str] = None,
        diagnostic_metadata: Optional[dict[str, Any]] = None,
        invocation_options: RuntimeInvocationOptions | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        del log_callback
        system = self._execute_task_system_prompt(
            diagnostic_label, diagnostic_metadata, invocation_options
        )
        # ``execute_task`` historically builds its own role-owned system
        # message. Preserve that contract while allowing one invocation to
        # add a standard request option such as discovery JSON output.
        effective_options = invocation_options
        if effective_options is not None and effective_options.system_prompt is None:
            effective_options = replace(effective_options, system_prompt=system)
        output = await self._chat(
            system=system,
            user=prompt,
            timeout_seconds=timeout_seconds,
            invocation_options=effective_options,
            diagnostic_label=diagnostic_label,
            diagnostic_metadata=diagnostic_metadata,
        )
        return {
            "status": "completed",
            "output": output,
            "diagnostics": dict(getattr(self, "_last_runtime_diagnostics", {})),
            "provider_response_observability": dict(
                getattr(self, "_last_response_shape_observability", {})
            ),
        }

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
        del source_brain
        del isolate_workspace_context
        del no_output_timeout_seconds
        # PlanningSessionService owns the artifact contract and sends it in
        # the rendered user prompt. Provider adapters must not redefine it.
        system = _GENERIC_SYSTEM
        output = await self._chat(
            system=system,
            user=prompt,
            timeout_seconds=timeout_seconds,
            invocation_options=invocation_options,
            diagnostic_metadata={
                "stage": str(session_prefix or "provider_invocation").replace("-", "_")
            },
        )
        return {
            "status": "completed",
            "output": output,
            "backend": self.backend_descriptor.name,
            "model_family": self._model_name(),
            "role": self.backend_role,
            "diagnostics": dict(getattr(self, "_last_runtime_diagnostics", {})),
            "provider_response_observability": dict(
                getattr(self, "_last_response_shape_observability", {})
            ),
            "runtime_configuration": (
                self.runtime_configuration.to_dict()
                if self.runtime_configuration is not None
                else None
            ),
        }

    async def pause_session(self) -> None:
        raise UnsupportedCapabilityError(
            "Backend 'openai_chat_completions' does not support checkpoint pause."
        )

    async def resume_session(self, checkpoint_name: Optional[str] = None) -> str:
        raise UnsupportedCapabilityError(
            "Backend 'openai_chat_completions' does not support checkpoint resume."
        )

    async def stop_session(self) -> None:
        raise UnsupportedCapabilityError(
            "Backend 'openai_chat_completions' does not support remote stop."
        )

    async def get_session_context(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "task_id": self.task_id,
            "session_key": self.response_session_key,
            "backend": self.backend_descriptor.name,
            "model": self._model_name(),
        }

    def get_backend_metadata(self) -> dict[str, Any]:
        model_family = self._model_name()
        payload = {
            "backend": self.backend_descriptor.name,
            "display_name": self.backend_descriptor.display_name,
            "implementation": self.backend_descriptor.implementation,
            "model_family": model_family,
            "agent_interface": self.describe_interface().to_dict(),
            "capabilities": self.backend_descriptor.capabilities.to_dict(),
        }
        if self.runtime_configuration and self.runtime_configuration.adaptation_profile:
            payload["adaptation_profile"] = (
                self.runtime_configuration.adaptation_profile
            )
        if self.runtime_configuration is not None:
            payload["role"] = self.backend_role
            payload["runtime_configuration"] = self.runtime_configuration.to_dict()
        return payload

    def describe_interface(self) -> AgentInterfaceDescriptor:
        model_family = self._model_name()
        profile = (
            self._adaptation_profile(model_family)
            if self.runtime_configuration
            and self.runtime_configuration.adaptation_profile
            else None
        )
        return AgentInterfaceDescriptor(
            backend=self.backend_descriptor.name,
            model_family=model_family,
            planning_prompt_template="assemble_planning_prompt",
            execution_prompt_template="assemble_execution_prompt",
            prompt_dialect=(
                profile.prompt_dialect if profile else "openai_chat_completions"
            ),
            tool_capability_map={
                "shell": False,
                "filesystem": False,
                "checkpoint_resume": False,
                "streaming": False,
            },
            tool_shape=profile.tool_shape if profile else "none",
            preferred_retry_strategy=RetryStrategy(
                planning="schema_first",
                execution="single_retry_compact_prompt",
                completion="schema_first",
            ),
            context_window_policy=ContextWindowPolicy(
                max_input_tokens=self.backend_descriptor.capabilities.max_context_tokens,
                overflow_strategy="truncate_and_retry",
                compaction_strategy=(
                    profile.context_window_policy if profile else "truncate_context"
                ),
            ),
        )

    def _adaptation_profile(self, model_family: str):
        if self.runtime_configuration and self.runtime_configuration.adaptation_profile:
            return get_adaptation_profile(self.runtime_configuration.adaptation_profile)
        # Stage A migration fallback for legacy unscoped/direct adapter calls.
        profile = resolve_adaptation_profile(
            backend=self.backend_descriptor.name,
            model_family=model_family,
        )
        if (
            profile.backend == "*"
            or profile.name in self.backend_descriptor.config.adaptation_profiles
        ):
            return profile
        if self.backend_descriptor.config.adaptation_profiles:
            return get_adaptation_profile(
                self.backend_descriptor.config.adaptation_profiles[0]
            )
        return profile

    def get_interface_descriptor(self) -> AgentInterfaceDescriptor:
        return self.describe_interface()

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


def _raw_chat_completion_content(body: Any) -> Any:
    if not isinstance(body, dict):
        return None
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    return message.get("content")


def _extract_chat_completion_content(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    return _normalize_chat_content_value(message.get("content"))


def create_runtime(*args, **kwargs) -> OpenAIChatCompletionsRuntime:
    runtime = OpenAIChatCompletionsRuntime(*args, **kwargs)
    runtime._approved_runtime_configuration = runtime.runtime_configuration
    return runtime
