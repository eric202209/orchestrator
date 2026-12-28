"""Direct, application-owned OpenAI-compatible Protocol v2 provider."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.services.agents.request_places import blocking_request_place
from app.services.agents.single_model_deployment import (
    canonical_generation_api_key,
    canonical_generation_chat_base_url,
    low_resource_single_model_enabled,
)
from app.services.planning.providers.base import (
    ExecutionMetadata,
    PlanningProviderExecutionError,
    PlanningRequest,
    PlanningResponse,
    ProviderCapabilities,
    ProviderDiagnostics,
    ProviderFailureOrigin,
    ProviderHealth,
    ProviderRuntimeInformation,
    ProviderTokenUsage,
)
from app.services.execution.workflow_lifecycle import (
    ReservationStatus,
    WorkflowInputLimitExceeded,
    WorkflowResourceExhausted,
    admit_provider_request,
    current_planning_identity,
    enforcement_enabled,
    require_provider_input_bound,
)


DIRECT_PROVIDER_VERSION = "28r-1"
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
ENFORCED_PLANNING_OUTPUT_TOKEN_BOUND = 4096
HEALTH_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger(__name__)


class DirectProviderConfigurationError(ValueError):
    """The direct provider cannot be safely constructed from configuration."""


class _DirectProviderFailure(RuntimeError):
    def __init__(
        self,
        classification: str,
        detail: str,
        *,
        stage: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.classification = classification
        self.stage = stage
        self.details = dict(details or {})
        super().__init__(str(detail or classification)[:500])


@dataclass(frozen=True)
class _DirectConfiguration:
    endpoint: str
    health_endpoint: str
    origin: str
    model: str
    api_key: str
    timeout_seconds: int
    max_completion_tokens: int
    temperature: float


@dataclass(frozen=True)
class _RawProviderResponse:
    status_code: int
    content_type: str
    body: bytes
    timings_seconds: Mapping[str, float]


class DirectOpenAICompatiblePlanningProvider:
    """Generate semantic candidates through an application-owned HTTP body."""

    def __init__(self, db: Any):
        self.db = db
        self._configuration = _load_configuration()
        self._cancel_requested = threading.Event()
        self._active_client: httpx.Client | None = None
        self._active_client_lock = threading.Lock()

    @property
    def name(self) -> str:
        return "direct_openai_compatible"

    @property
    def version(self) -> str:
        return DIRECT_PROVIDER_VERSION

    @property
    def capabilities(self) -> ProviderCapabilities:
        configuration = self._configuration
        return ProviderCapabilities(
            supports_reasoning_control=True,
            supports_response_format=False,
            supports_tool_calling=False,
            supports_deterministic_sampling=configuration.temperature == 0.0,
            supports_prompt_ownership=True,
            supports_request_ownership=True,
            supports_streaming=True,
            supports_cancellation=True,
            supports_timeout_control=True,
            supports_structured_output=False,
            supports_seed=False,
            supports_top_p=False,
            # /models is probed opportunistically, but gateway support varies.
            supports_health_endpoint=False,
        )

    def runtime_information(self) -> ProviderRuntimeInformation:
        configuration = self._configuration
        return ProviderRuntimeInformation(
            provider_name=self.name,
            provider_version=self.version,
            runtime_name="openai_compatible_http",
            model=configuration.model,
            adaptation_profile=None,
            details={
                "endpoint_origin": configuration.origin,
                "reasoning_mode": "chat_template_kwargs.enable_thinking=false",
                "sampling_mode": (
                    "temperature=0"
                    if configuration.temperature == 0.0
                    else "temperature=configured"
                ),
                "timeout_seconds": configuration.timeout_seconds,
                "max_completion_tokens": configuration.max_completion_tokens,
                "response_mode": "streaming_sse",
                "authentication": (
                    "bearer_configured" if configuration.api_key else "none"
                ),
            },
        )

    def health(self) -> ProviderHealth:
        """Run only the bounded, non-generation /models probe."""

        configuration = self._configuration
        started_at = time.monotonic()
        try:
            with httpx.Client(
                timeout=min(HEALTH_TIMEOUT_SECONDS, configuration.timeout_seconds)
            ) as client:
                response = client.get(
                    configuration.health_endpoint,
                    headers=_headers(configuration.api_key),
                )
            status_code = int(response.status_code)
        except httpx.TimeoutException:
            return ProviderHealth(
                available=False,
                ready=False,
                status="unreachable",
                errors=("health probe timed out",),
            )
        except httpx.HTTPError as exc:
            return ProviderHealth(
                available=False,
                ready=False,
                status="unreachable",
                errors=(f"{type(exc).__name__}: transport error",),
            )
        except Exception as exc:
            return ProviderHealth(
                available=False,
                ready=False,
                status="unreachable",
                errors=(f"{type(exc).__name__}: unexpected health failure",),
            )

        latency = round(time.monotonic() - started_at, 3)
        if 200 <= status_code < 300:
            return ProviderHealth(
                available=True,
                ready=True,
                status="reachable",
                warnings=(f"health probe latency {latency}s",),
            )
        if status_code in {404, 405, 501}:
            return ProviderHealth(
                available=True,
                ready=False,
                status="unsupported",
                errors=(f"health endpoint HTTP {status_code}",),
            )
        if status_code in {401, 403}:
            return ProviderHealth(
                available=True,
                ready=False,
                status="misconfigured",
                errors=(f"health endpoint HTTP {status_code}",),
            )
        return ProviderHealth(
            available=False,
            ready=False,
            status="unreachable",
            errors=(f"health endpoint HTTP {status_code}",),
        )

    def cancel(self) -> None:
        """Cancel the active request and close its client at the boundary."""

        self._cancel_requested.set()
        with self._active_client_lock:
            client = self._active_client
        if client is not None:
            client.close()

    def build_request_body(self, request: PlanningRequest) -> dict[str, Any]:
        """Build the complete allowlisted gateway body for bounded evidence/tests."""

        configuration = self._configuration
        if request.reasoning.enabled is True:
            raise DirectProviderConfigurationError(
                "direct provider only supports reasoning disabled"
            )
        if request.sampling.top_p is not None:
            raise DirectProviderConfigurationError(
                "direct provider does not support top_p"
            )
        if request.sampling.seed is not None:
            raise DirectProviderConfigurationError(
                "direct provider does not support seed"
            )
        temperature = (
            configuration.temperature
            if request.sampling.temperature is None
            else request.sampling.temperature
        )
        if not isinstance(temperature, (int, float)) or isinstance(temperature, bool):
            raise DirectProviderConfigurationError("temperature must be numeric")
        if not math.isfinite(float(temperature)) or float(temperature) < 0:
            raise DirectProviderConfigurationError(
                "temperature must be finite and non-negative"
            )
        max_tokens = request.runtime_options.max_output_tokens
        if max_tokens is None:
            max_tokens = configuration.max_completion_tokens
        if (
            not isinstance(max_tokens, int)
            or isinstance(max_tokens, bool)
            or max_tokens < 1
        ):
            raise DirectProviderConfigurationError(
                "max completion tokens must be positive"
            )
        if enforcement_enabled():
            max_tokens = min(max_tokens, ENFORCED_PLANNING_OUTPUT_TOKEN_BOUND)
        return {
            "model": configuration.model,
            "messages": list(build_application_owned_messages(request)),
            "temperature": float(temperature),
            "max_tokens": max_tokens,
            "stream": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }

    def generate(self, request: PlanningRequest) -> PlanningResponse:
        started_at = time.monotonic()
        timings: dict[str, float] = {}
        configuration = self._configuration
        effective_timeout = min(
            configuration.timeout_seconds,
            request.runtime_options.timeout_seconds,
        )
        deadline = started_at + float(effective_timeout)
        base_details = {
            "provider": self.name,
            "model": configuration.model,
            "timeout_seconds": effective_timeout,
            "failure_stage": "request_construction",
        }
        try:
            self._ensure_not_cancelled(request, deadline)
            request_started_at = time.monotonic()
            body = self.build_request_body(request)
            encoded_body = json.dumps(
                body, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            timings["request_construction_seconds"] = round(
                time.monotonic() - request_started_at, 3
            )
            if len(encoded_body) > MAX_REQUEST_BYTES:
                raise _DirectProviderFailure(
                    "provider_configuration_failure",
                    "application-owned request exceeds bounded request size",
                    stage="request_construction",
                    details={"request_length_bytes": len(encoded_body)},
                )
            self._ensure_not_cancelled(request, deadline)
            with blocking_request_place(
                configuration.endpoint,
                still_wanted=lambda: self._ensure_not_cancelled(request, math.inf),
            ) as place:
                # Waiting for other requests is not this request's time.
                deadline += place.get("planning_lock_wait_seconds", 0)
                raw_response = self._post(
                    encoded_body,
                    request,
                    deadline,
                    timings,
                )
            self._ensure_not_cancelled(request, deadline)
            candidate, response_metadata, token_usage = _parse_response(
                raw_response, timings
            )
            self._ensure_not_cancelled(request, deadline)
            candidate_length_bytes = len(candidate.encode("utf-8"))
            latency = round(time.monotonic() - started_at, 3)
            diagnostics = {
                **base_details,
                "failure_stage": "completed",
                "http_status": raw_response.status_code,
                "response_content_type": raw_response.content_type,
                "response_length_bytes": len(raw_response.body),
                "candidate_length_bytes": candidate_length_bytes,
                "latency_seconds": latency,
                "timings_seconds": dict(timings),
                **response_metadata,
            }
            logger.info(
                "[PHASE28RV_TIMING] provider=%s model=%s artifact=%s "
                "prompt_length=%s manifest_source_count=%s metadata_hash=%s "
                "candidate_bytes=%s timings=%s",
                self.name,
                configuration.model,
                request.artifact_kind.value,
                len(request.prompt),
                _manifest_source_count(request),
                _request_metadata_hash(request),
                candidate_length_bytes,
                dict(timings),
            )
            return PlanningResponse(
                candidate_text=candidate,
                provider_name=self.name,
                provider_version=self.version,
                diagnostics=ProviderDiagnostics(
                    category="provider_success", details=diagnostics
                ),
                latency_seconds=latency,
                completion_metadata={
                    "status": "completed",
                    "http_status": raw_response.status_code,
                    "response_mode": response_metadata["response_mode"],
                    "candidate_length_bytes": candidate_length_bytes,
                },
                token_usage=token_usage,
                runtime_metadata=ExecutionMetadata(
                    runtime_name="openai_compatible_http",
                    model=configuration.model,
                    details={
                        "http_status": raw_response.status_code,
                        "response_content_type": raw_response.content_type,
                        "response_length_bytes": len(raw_response.body),
                        "candidate_length_bytes": candidate_length_bytes,
                        "response_mode": response_metadata["response_mode"],
                        "timings_seconds": dict(timings),
                    },
                ),
            )
        except DirectProviderConfigurationError as exc:
            raise _as_execution_error(
                "provider_configuration_failure",
                str(exc),
                origin=ProviderFailureOrigin.INVOCATION,
                details={**base_details, "exception_type": type(exc).__name__},
            ) from exc
        except WorkflowResourceExhausted as exc:
            raise _as_execution_error(
                "workflow_resource_exhausted",
                str(exc),
                origin=ProviderFailureOrigin.INVOCATION,
                details={
                    **base_details,
                    "failure_stage": "resource_admission",
                    "resource_outcome": exc.outcome.value,
                    "resource_stage": exc.stage,
                    "resource_runtime_role": exc.runtime_role,
                    "retryable": False,
                },
            ) from exc
        except WorkflowInputLimitExceeded as exc:
            raise _as_execution_error(
                "workflow_input_limit_exceeded",
                str(exc),
                origin=ProviderFailureOrigin.INVOCATION,
                details={
                    **base_details,
                    "failure_stage": "input_bound",
                    "input_bytes": exc.input_bytes,
                    "max_input_bytes": exc.max_input_bytes,
                    "retryable": False,
                },
            ) from exc
        except _DirectProviderFailure as exc:
            classification = exc.classification
            if time.monotonic() >= deadline and classification != "provider_cancelled":
                classification = "provider_timeout"
            details = {
                **base_details,
                **exc.details,
                "timings_seconds": dict(timings),
                "failure_stage": exc.stage,
                "latency_seconds": round(time.monotonic() - started_at, 3),
                "exception_type": type(exc).__name__,
                "retryable": exc.details.get(
                    "retryable",
                    classification in {"provider_timeout", "transport_failure"},
                ),
            }
            raise _as_execution_error(
                classification,
                str(exc),
                origin=ProviderFailureOrigin.FAILED_RESULT,
                details=details,
            ) from exc
        except httpx.TimeoutException as exc:
            raise _as_execution_error(
                "provider_timeout",
                "direct provider request exceeded its total deadline",
                origin=ProviderFailureOrigin.INVOCATION,
                details={
                    **base_details,
                    "timings_seconds": dict(timings),
                    "failure_stage": "transport",
                    "latency_seconds": round(time.monotonic() - started_at, 3),
                    "exception_type": type(exc).__name__,
                    "retryable": True,
                },
            ) from exc
        except httpx.HTTPError as exc:
            classification = (
                "provider_cancelled"
                if self._cancel_requested.is_set()
                else "transport_failure"
            )
            raise _as_execution_error(
                classification,
                "direct provider transport failed",
                origin=ProviderFailureOrigin.INVOCATION,
                details={
                    **base_details,
                    "timings_seconds": dict(timings),
                    "failure_stage": "transport",
                    "latency_seconds": round(time.monotonic() - started_at, 3),
                    "exception_type": type(exc).__name__,
                    "retryable": classification == "transport_failure",
                },
            ) from exc
        except Exception as exc:
            raise _as_execution_error(
                "unexpected_provider_failure",
                "unexpected direct provider failure",
                origin=ProviderFailureOrigin.INVOCATION,
                details={
                    **base_details,
                    "timings_seconds": dict(timings),
                    "failure_stage": "unexpected",
                    "latency_seconds": round(time.monotonic() - started_at, 3),
                    "exception_type": type(exc).__name__,
                    "retryable": False,
                },
            ) from exc
        finally:
            self._cancel_requested.clear()

    def _post(
        self,
        encoded_body: bytes,
        request: PlanningRequest,
        deadline: float,
        timings: dict[str, float],
    ) -> _RawProviderResponse:
        self._ensure_not_cancelled(request, deadline)
        require_provider_input_bound(
            encoded_body,
            stage=request.artifact_kind.value,
            runtime_role="planning",
        )
        remaining = _remaining(deadline)
        timeout = httpx.Timeout(
            remaining,
            connect=remaining,
            read=remaining,
            write=remaining,
            pool=remaining,
        )
        lease = admit_provider_request(
            self.db,
            identity=current_planning_identity(),
            stage=request.artifact_kind.value,
            runtime_role="planning",
            timeout_seconds=remaining,
        )
        if lease.timeout_seconds is not None:
            deadline = min(deadline, time.monotonic() + lease.timeout_seconds)
            remaining = _remaining(deadline)
            timeout = httpx.Timeout(
                remaining,
                connect=remaining,
                read=remaining,
                write=remaining,
                pool=remaining,
            )
        client = httpx.Client(timeout=timeout)
        with self._active_client_lock:
            self._active_client = client
        try:
            request_started_at = time.monotonic()
            with client.stream(
                "POST",
                self._configuration.endpoint,
                headers=_headers(self._configuration.api_key),
                content=encoded_body,
            ) as response:
                request_elapsed = round(time.monotonic() - request_started_at, 3)
                timings["connection_established_seconds"] = request_elapsed
                timings["gateway_request_accepted_seconds"] = request_elapsed
                status_code = int(response.status_code)
                content_type = str(response.headers.get("content-type", "")).strip()
                body = _read_bounded_response(response, deadline, request, timings)
                lease.usage = _reported_usage(body)
                if not 200 <= status_code < 300:
                    lease.finish(
                        ReservationStatus.FAILED, outcome_code="provider_http_failure"
                    )
                    raise _DirectProviderFailure(
                        "provider_http_failure",
                        f"direct provider returned HTTP {status_code}",
                        stage="http_status",
                        details={
                            "http_status": status_code,
                            "response_content_type": content_type,
                            "response_length_bytes": len(body),
                            "retryable": status_code >= 500,
                        },
                    )
                lease.finish(
                    ReservationStatus.COMPLETED, outcome_code="provider_completed"
                )
                return _RawProviderResponse(
                    status_code,
                    content_type,
                    body,
                    dict(timings),
                )
        except httpx.TimeoutException:
            lease.finish(ReservationStatus.TIMED_OUT, outcome_code="provider_timeout")
            raise
        except _DirectProviderFailure as exc:
            lease.finish(
                (
                    ReservationStatus.CANCELLED
                    if exc.classification == "provider_cancelled"
                    else ReservationStatus.FAILED
                ),
                outcome_code=exc.classification,
            )
            raise
        except httpx.HTTPError as exc:
            lease.finish(
                (
                    ReservationStatus.CANCELLED
                    if self._cancel_requested.is_set()
                    else ReservationStatus.FAILED
                ),
                outcome_code=(
                    "cancelled_locally"
                    if self._cancel_requested.is_set()
                    else "transport_failed"
                ),
            )
            raise
        finally:
            with self._active_client_lock:
                if self._active_client is client:
                    self._active_client = None
            client.close()

    def _ensure_not_cancelled(self, request: PlanningRequest, deadline: float) -> None:
        event = request.metadata.get("cancel_event")
        event_cancelled = callable(getattr(event, "is_set", None)) and event.is_set()
        if self._cancel_requested.is_set() or event_cancelled:
            raise _DirectProviderFailure(
                "provider_cancelled",
                "direct provider request was cancelled",
                stage="cancellation",
                details={"retryable": False},
            )
        if _remaining(deadline) <= 0:
            raise _DirectProviderFailure(
                "provider_timeout",
                "direct provider total deadline expired",
                stage="deadline",
                details={"retryable": True},
            )


def build_application_owned_messages(
    request: PlanningRequest,
) -> tuple[dict[str, str], ...]:
    """Return the exact application-owned model-facing message boundary."""

    return ({"role": "user", "content": request.prompt},)


def _load_configuration() -> _DirectConfiguration:
    if low_resource_single_model_enabled():
        backend_name = str(
            getattr(settings, "PLANNING_BACKEND", None)
            or getattr(settings, "EXECUTION_BACKEND", None)
            or getattr(settings, "AGENT_BACKEND", "")
        ).strip()
        base_url = canonical_generation_chat_base_url(backend_name)
        model = (
            str(getattr(settings, "PLANNER_MODEL", "") or "").strip()
            or str(getattr(settings, "EXECUTION_MODEL", "") or "").strip()
            or (
                str(getattr(settings, "OLLAMA_AGENT_MODEL", "") or "").strip()
                if backend_name == "direct_ollama"
                else str(getattr(settings, "PLANNING_DIRECT_MODEL", "") or "").strip()
            )
        )
        api_key = canonical_generation_api_key(backend_name)
    else:
        base_url = str(getattr(settings, "PLANNING_DIRECT_BASE_URL", "") or "").strip()
        model = str(getattr(settings, "PLANNING_DIRECT_MODEL", "") or "").strip()
        api_key = str(getattr(settings, "PLANNING_DIRECT_API_KEY", "") or "").strip()
    if not base_url:
        raise DirectProviderConfigurationError("PLANNING_DIRECT_BASE_URL is required")
    if not model:
        raise DirectProviderConfigurationError("PLANNING_DIRECT_MODEL is required")
    parsed = urlsplit(base_url.rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise DirectProviderConfigurationError(
            "PLANNING_DIRECT_BASE_URL must be an http(s) URL"
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise DirectProviderConfigurationError(
            "PLANNING_DIRECT_BASE_URL must not contain credentials or query data"
        )
    if any(character in api_key for character in "\r\n"):
        raise DirectProviderConfigurationError("PLANNING_DIRECT_API_KEY is invalid")
    timeout = _positive_setting("PLANNING_DIRECT_TIMEOUT_SECONDS", 360, minimum=1)
    max_tokens = _positive_setting(
        "PLANNING_DIRECT_MAX_COMPLETION_TOKENS", 16_384, minimum=1
    )
    raw_temperature = getattr(settings, "PLANNING_DIRECT_TEMPERATURE", 0.0)
    try:
        temperature = float(raw_temperature)
    except (TypeError, ValueError) as exc:
        raise DirectProviderConfigurationError(
            "PLANNING_DIRECT_TEMPERATURE must be numeric"
        ) from exc
    if not math.isfinite(temperature) or temperature < 0:
        raise DirectProviderConfigurationError(
            "PLANNING_DIRECT_TEMPERATURE must be finite and non-negative"
        )
    normalized_base = base_url.rstrip("/")
    return _DirectConfiguration(
        endpoint=f"{normalized_base}/chat/completions",
        health_endpoint=f"{normalized_base}/models",
        origin=f"{parsed.scheme}://{parsed.netloc}",
        model=model,
        api_key=api_key,
        timeout_seconds=timeout,
        max_completion_tokens=max_tokens,
        temperature=temperature,
    )


def _positive_setting(name: str, default: int, *, minimum: int) -> int:
    value = getattr(settings, name, default)
    if isinstance(value, bool):
        raise DirectProviderConfigurationError(f"{name} must be a positive integer")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise DirectProviderConfigurationError(
            f"{name} must be a positive integer"
        ) from exc
    if str(value).strip() != str(normalized) or normalized < minimum:
        raise DirectProviderConfigurationError(f"{name} must be a positive integer")
    return normalized


def _headers(api_key: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _manifest_source_count(request: PlanningRequest) -> int | None:
    protocol_input = request.protocol_input
    sources = (
        protocol_input.get("sources") if isinstance(protocol_input, Mapping) else None
    )
    return len(sources) if isinstance(sources, (list, tuple)) else None


def _request_metadata_hash(request: PlanningRequest) -> str:
    bounded = {
        "artifact_kind": request.artifact_kind.value,
        "project_id": request.project_id,
    }
    for key in (
        "manifest_id",
        "manifest_hash",
        "brief_checkpoint_id",
        "brief_hash",
    ):
        if key in request.metadata:
            bounded[key] = request.metadata[key]
    return hashlib.sha256(
        json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DirectProviderFailure(
            "provider_timeout",
            "direct provider total deadline expired",
            stage="deadline",
            details={"retryable": True},
        )
    return remaining


def _read_bounded_response(
    response: Any,
    deadline: float,
    request: PlanningRequest,
    timings: dict[str, float],
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    started_at = time.monotonic()
    first_byte_at: float | None = None
    try:
        for chunk in response.iter_bytes():
            if not isinstance(chunk, bytes):
                raise _DirectProviderFailure(
                    "provider_output_failure",
                    "provider response stream yielded non-bytes",
                    stage="response_stream",
                )
            if not chunk:
                continue
            if first_byte_at is None:
                first_byte_at = time.monotonic()
                timings["first_response_byte_seconds"] = round(
                    first_byte_at - started_at, 3
                )
            _remaining(deadline)
            event = request.metadata.get("cancel_event")
            if callable(getattr(event, "is_set", None)) and event.is_set():
                raise _DirectProviderFailure(
                    "provider_cancelled",
                    "direct provider response stream was cancelled",
                    stage="response_stream",
                    details={"retryable": False},
                )
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise _DirectProviderFailure(
                    "provider_output_failure",
                    "provider response exceeds bounded response size",
                    stage="response_stream",
                    details={"response_length_bytes": total},
                )
            chunks.append(chunk)
    except _DirectProviderFailure:
        raise
    except UnicodeError as exc:
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response is not valid UTF-8",
            stage="response_stream",
            details={"response_length_bytes": total},
        ) from exc
    timings["last_response_byte_seconds"] = round(time.monotonic() - started_at, 3)
    return b"".join(chunks)


def _reported_usage(body: bytes) -> Any:
    """The usage object of a JSON body, or of the last stream event with one."""

    text = body.decode("utf-8", errors="replace")
    for candidate in (text, *reversed(text.splitlines())):
        try:
            event = json.loads(candidate.removeprefix("data:"))
        except ValueError:
            continue
        if isinstance(event, Mapping) and event.get("usage") is not None:
            return event["usage"]
    return None


def _parse_response(
    response: _RawProviderResponse,
    timings: dict[str, float],
) -> tuple[str, dict[str, Any], ProviderTokenUsage | None]:
    started_at = time.monotonic()
    content_type = response.content_type.lower()
    if "text/event-stream" in content_type:
        return _parse_sse(response.body, timings, started_at)
    if "json" not in content_type:
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response content type is unsupported",
            stage="response_validation",
            details={"response_content_type": response.content_type},
        )
    try:
        body = json.loads(response.body.decode("utf-8"))
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response envelope is not valid JSON",
            stage="response_validation",
        ) from exc
    return _parse_json_envelope(body, timings, started_at)


def _parse_json_envelope(
    body: Any,
    timings: dict[str, float],
    started_at: float,
) -> tuple[str, dict[str, Any], ProviderTokenUsage | None]:
    if not isinstance(body, Mapping):
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response envelope is not an object",
            stage="response_validation",
        )
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response must contain exactly one choice",
            stage="response_validation",
            details={
                "choice_count": len(choices) if isinstance(choices, list) else None
            },
        )
    choice = choices[0]
    message = choice.get("message") if isinstance(choice, Mapping) else None
    if not isinstance(message, Mapping) or message.get("role") != "assistant":
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response does not contain one final assistant message",
            stage="response_validation",
        )
    timings["response_envelope_validation_seconds"] = round(
        time.monotonic() - started_at, 3
    )
    extraction_started_at = time.monotonic()
    content = message.get("content")
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if not isinstance(content, str) or not content.strip():
        detail = (
            "provider response contains reasoning without assistant content"
            if reasoning
            else "provider response assistant content is empty"
        )
        raise _DirectProviderFailure(
            "provider_output_failure", detail, stage="response_validation"
        )
    if isinstance(choice, Mapping) and choice.get("finish_reason") == "length":
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response ended at the output limit",
            stage="response_validation",
        )
    timings["semantic_candidate_extraction_seconds"] = round(
        time.monotonic() - extraction_started_at, 3
    )
    return (
        content,
        {
            "response_mode": "json",
            "finish_reason": (
                choice.get("finish_reason") if isinstance(choice, Mapping) else None
            ),
            "reasoning_content_observed": bool(reasoning),
        },
        ProviderTokenUsage.from_reported(body.get("usage")),
    )


def _parse_sse(
    body: bytes,
    timings: dict[str, float],
    started_at: float,
) -> tuple[str, dict[str, Any], ProviderTokenUsage | None]:
    try:
        text = body.decode("utf-8")
    except UnicodeError as exc:
        raise _DirectProviderFailure(
            "provider_output_failure",
            "provider response is not valid UTF-8",
            stage="response_validation",
        ) from exc
    content_parts: list[str] = []
    reasoning_observed = False
    finished = False
    saw_done = False
    event_data: list[str] = []
    usage: ProviderTokenUsage | None = None
    finish_reason: str | None = None

    def consume_event(data_lines: list[str]) -> None:
        nonlocal finished, saw_done, reasoning_observed, usage, finish_reason
        if not data_lines:
            return
        data = "\n".join(data_lines)
        if data == "[DONE]":
            saw_done = True
            return
        try:
            event = json.loads(data)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise _DirectProviderFailure(
                "provider_output_failure",
                "provider stream event is not valid JSON",
                stage="response_validation",
            ) from exc
        if not isinstance(event, Mapping):
            raise _DirectProviderFailure(
                "provider_output_failure",
                "provider stream event is not an object",
                stage="response_validation",
            )
        choices = event.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise _DirectProviderFailure(
                "provider_output_failure",
                "provider stream event must contain exactly one choice",
                stage="response_validation",
            )
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice, Mapping) else None
        if not isinstance(delta, Mapping):
            raise _DirectProviderFailure(
                "provider_output_failure",
                "provider stream event lacks a delta",
                stage="response_validation",
            )
        part = delta.get("content")
        if part is not None:
            if not isinstance(part, str):
                raise _DirectProviderFailure(
                    "provider_output_failure",
                    "provider stream content is not text",
                    stage="response_validation",
                )
            content_parts.append(part)
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        reasoning_observed = reasoning_observed or bool(reasoning)
        current_finish_reason = (
            choice.get("finish_reason") if isinstance(choice, Mapping) else None
        )
        if current_finish_reason is not None:
            finish_reason = str(current_finish_reason)
            finished = True
            if finish_reason == "length":
                raise _DirectProviderFailure(
                    "provider_output_failure",
                    "provider stream ended at the output limit",
                    stage="response_validation",
                )
        usage = ProviderTokenUsage.from_reported(event.get("usage")) or usage

    for line in text.splitlines():
        if line == "":
            consume_event(event_data)
            event_data = []
        elif line.startswith(":"):
            continue
        elif line.startswith("data:"):
            event_data.append(line[5:].lstrip(" "))
        elif (
            line.startswith("event:")
            or line.startswith("id:")
            or line.startswith("retry:")
        ):
            continue
        else:
            raise _DirectProviderFailure(
                "provider_output_failure",
                "provider stream contains an unsupported field",
                stage="response_validation",
            )
    consume_event(event_data)
    if not finished or not saw_done:
        raise _DirectProviderFailure(
            "transport_failure",
            "provider response stream ended before a final candidate",
            stage="response_stream",
        )
    timings["response_envelope_validation_seconds"] = round(
        time.monotonic() - started_at, 3
    )
    extraction_started_at = time.monotonic()
    candidate = "".join(content_parts)
    if not candidate.strip():
        detail = (
            "provider stream contains reasoning without assistant content"
            if reasoning_observed
            else "provider stream assistant content is empty"
        )
        raise _DirectProviderFailure(
            "provider_output_failure", detail, stage="response_validation"
        )
    timings["semantic_candidate_extraction_seconds"] = round(
        time.monotonic() - extraction_started_at, 3
    )
    return (
        candidate,
        {
            "response_mode": "streaming_sse",
            "finish_reason": finish_reason,
            "reasoning_content_observed": reasoning_observed,
        },
        usage,
    )


def _as_execution_error(
    classification: str,
    detail: str,
    *,
    origin: ProviderFailureOrigin,
    details: Mapping[str, Any],
) -> PlanningProviderExecutionError:
    return PlanningProviderExecutionError(
        classification=classification,
        detail=detail,
        origin=origin,
        diagnostics=ProviderDiagnostics(category=classification, details=dict(details)),
    )


__all__ = [
    "DIRECT_PROVIDER_VERSION",
    "DirectOpenAICompatiblePlanningProvider",
    "DirectProviderConfigurationError",
    "build_application_owned_messages",
]
