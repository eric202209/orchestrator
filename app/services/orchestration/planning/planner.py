"""Planner-stage helpers for orchestration."""

from __future__ import annotations

import asyncio
import ast
from contextlib import asynccontextmanager, suppress
import errno
import hashlib
import inspect
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

from app.services.workspace.file_lock import fcntl
from ..policy import (
    MINIMAL_PLANNING_TIMEOUT_SECONDS,
    PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS,
    PLANNING_REPAIR_TIMEOUT_SECONDS,
    ULTRA_MINIMAL_PLANNING_TIMEOUT_SECONDS,
)
from app.config import settings
from app.services.agents.runtime_configuration import BackendRole
from app.services.agents.runtime_invocation import (
    RuntimeInvocationOptions,
    planning_repair_invocation_options,
)
from app.services.execution.workflow_lifecycle import (
    ReservationStatus,
    WorkflowResourceExhausted,
    admit_provider_request,
    is_workflow_dispatch_refusal,
    require_provider_input_bound,
)
from app.services.agents.single_model_deployment import (
    canonical_generation_api_key,
    canonical_generation_chat_base_url,
    low_resource_single_model_enabled,
)
from app.services.orchestration.operations.file_ops_contract import (
    ReplaceOperationMode,
    classify_replace_operation,
    operation_has_file_op_path,
)
from app.services.orchestration.planning.change_prompt import build_change_prompt
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.prompt_contracts import (
    render_operator_guidance,
)
from app.services.orchestration.planning.planner_contract_registry import (
    planner_grounding_evidence,
)
from app.services.orchestration.planning.source_operation_verification import (
    verify_replace_in_file,
)
from app.services.observability.planning_provider_evidence import (
    begin_planning_provider_evidence_from_runtime,
    inspect_chat_completion_response,
    PlanningRepairResponseEvidence,
    planning_response_evidence_target_from_runtime,
)
from .plan_sanitizer import (
    _command_is_placeholder_only,
    _command_is_plain_english_file_instruction,
    _command_is_python_c_content_write,
    _looks_like_safe_verification_command,
    _step_expected_files_are_structurally_empty,
    _step_is_implementation_heavy,
    _step_is_readonly_inspection,
    _uses_background_process,
    sanitize_common_plan_issues as _sanitize_common_plan_issues,
)

_logger = logging.getLogger(__name__)

DIRECT_PLANNING_PROMPT_CHAR_CAP = 12000
# Planning's own generation contract (PHASE34-PGR1).  Planning is a structured
# transformation task: it must spend its completion budget emitting the Plan
# rather than hidden reasoning.  P46C-01-C6: 4096 is the operator-approved fixed
# budget for a complete Plan; Discovery and every repair role own their own.
PLANNING_GENERATION_MAX_OUTPUT_TOKENS = 4096
PLANNING_GENERATION_CONTRACT_BACKENDS = frozenset({"openai_chat_completions"})
OPENCLAW_SESSION_LOCK_MARKERS = (
    "session file locked",
    "sessions.json.lock",
)
OPENCLAW_PLANNING_LOCK_PATH = Path(
    os.environ.get(
        "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK",
        str(Path(tempfile.gettempdir()) / "orchestrator-openclaw-planning.lock"),
    )
)
# Another Task's Planning request may use its whole timeout. Giving up earlier
# would fail this Task, or cost it its better prompt, for merely waiting. The
# limit starts again whenever another request gets its turn.
OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS = float(
    os.environ.get(
        "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS",
        str(MINIMAL_PLANNING_TIMEOUT_SECONDS),
    )
)
OPENCLAW_PLANNING_LOCK_POLL_SECONDS = float(
    os.environ.get("ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_POLL_SECONDS", "0.05")
)
# Names of this machine; they must not count as different model servers.
_LOCAL_HOST_NAMES = frozenset(
    {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}
)
WORKSPACE_PLAN_REFERENCE_RE = re.compile(
    r"(?i)(?:^|[\s`'\"(])(?:[A-Za-z0-9_./-]*/)?plan\.json(?:$|[\s`'\":,.)])"
)
# The provider-facing contract intentionally excludes Engine-owned or
# route-dependent fields. Normalization restores the canonical accepted Plan
# shape before Validator/APA/Execution consume it.
PLANNING_STEP_REQUIRED_KEYS = (
    "description",
    "verification",
    "expected_files",
)


def _repair_relative_path(value: Any) -> str:
    """Normalize an explicit current-directory prefix without losing dot dirs."""

    normalized = str(value or "").strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return Path(normalized).as_posix() if normalized else ""


def _estimate_prompt_tokens(prompt: str) -> int:
    return max(0, (len(prompt or "") + 3) // 4)


def _run_coroutine_from_sync(coro):
    """Run a coroutine for sync callers, including callers already inside an event loop."""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: Dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=runner, name="planner-sync-async-runner")
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


class PlanningRepairBudgetExceeded(RuntimeError):
    """Raised when the repair prompt exceeds the safe repair budget."""


class PlanningRepairNoOutputTimeout(TimeoutError):
    """Raised when a repair call produces no output before the no-output guard."""

    def __init__(self, message: str, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.runtime_diagnostics = diagnostics or {}


class PlanningRepairTimeout(TimeoutError):
    """Raised when the bounded repair call reaches a known timeout boundary."""

    def __init__(self, message: str, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.runtime_diagnostics = diagnostics or {}
        self.failure_category = self.runtime_diagnostics.get(
            "failure_category", "planning_repair_timeout"
        )
        self.provider_failure_classification = self.runtime_diagnostics.get(
            "provider_failure_classification"
        )


class PlanningRepairOutputContractViolation(RuntimeError):
    """Raised when repair returns prose or markdown-fenced JSON instead of a bare JSON array."""

    def __init__(self, message: str, diagnostics: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.runtime_diagnostics = diagnostics or {}


# The system message and request options sent beside the planning prompt.
_REQUEST_ENVELOPE_BYTES = 3000


def fits_provider_request(prompt: str) -> bool:
    encoded = json.dumps(prompt, ensure_ascii=True)
    return (
        len(encoded) + _REQUEST_ENVELOPE_BYTES
        <= settings.WORKFLOW_BUDGET_MAX_INPUT_BYTES
    )


class PlannerService:
    """Planning-stage fallback and repair helpers."""

    _NON_RUNNABLE_COMMAND_PREFIXES = (
        "write ",
        "edit ",
        "create files",
        "create file",
        "set up ",
        "setup ",
        "implement ",
        "add component",
        "update component",
        "verify ",
        "check ",
        "ensure ",
        "confirm ",
    )

    @staticmethod
    def is_openclaw_lock_contention(value: Any) -> bool:
        if isinstance(value, dict):
            candidates = [
                value.get("error"),
                value.get("output"),
                value.get("stderr"),
                value.get("message"),
            ]
            diagnostics = value.get("diagnostics")
            if isinstance(diagnostics, dict):
                candidates.extend(
                    [
                        diagnostics.get("error"),
                        diagnostics.get("stderr"),
                        diagnostics.get("message"),
                    ]
                )
            return any(
                PlannerService.is_openclaw_lock_contention(candidate)
                for candidate in candidates
                if candidate is not None
            )

        text = str(value or "").lower()
        return any(marker in text for marker in OPENCLAW_SESSION_LOCK_MARKERS)

    @staticmethod
    @asynccontextmanager
    async def _release_runtime_binding_on_exit(runtime: Any):
        """Release ``runtime``'s workspace binding however the block exits.

        Phase 37 Pre-B-F2B: covers a planning-lock wait timeout/cancellation,
        which previously skipped the release of an already-bound runtime.
        """
        try:
            yield
        finally:
            if runtime is not None and hasattr(
                runtime, "release_runtime_workspace_binding"
            ):
                runtime.release_runtime_workspace_binding()

    @staticmethod
    def _planning_lock_paths(runtime: Any) -> List[Path]:
        """One lock file per request that the runtime's server may have at once.

        The OpenClaw CLI has one session store per machine. It, and a runtime
        whose server is not known, use the one shared file.
        """
        try:
            host = urlsplit(str(getattr(runtime, "_base_url", None) or "")).hostname
        except Exception:
            # Not configured: the request itself reports that.
            host = None
        if not host:
            return [OPENCLAW_PLANNING_LOCK_PATH]
        if host in _LOCAL_HOST_NAMES:
            host = "localhost"
        server = hashlib.sha256(host.encode("utf-8")).hexdigest()[:12]
        shared = OPENCLAW_PLANNING_LOCK_PATH
        return [
            shared.with_name(f"{shared.stem}-{server}-{number}{shared.suffix}")
            for number in range(settings.PLANNING_MAX_PARALLEL_REQUESTS)
        ]

    @staticmethod
    @asynccontextmanager
    async def _openclaw_planning_lock_async(runtime: Any = None):
        """Hold one of the runtime's request places; the kernel frees it on exit."""

        paths = PlannerService._planning_lock_paths(runtime)
        paths[0].parent.mkdir(parents=True, exist_ok=True)
        handles: List[Any] = []
        held = None
        started_at = turn_at = time.monotonic()
        last_turn = None
        try:
            for path in paths:
                handles.append(path.open("a", encoding="utf-8"))
            while True:
                for path, handle in zip(paths, handles):
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        continue
                    held = handle
                    # Shows the others that the queue moves.
                    with suppress(OSError):
                        os.utime(path)
                    break
                now = time.monotonic()
                diagnostics = {
                    "planning_lock_path": str(path),
                    "planning_lock_wait_seconds": round(now - started_at, 3),
                }
                if held is not None:
                    break

                turn = max(os.fstat(handle.fileno()).st_mtime_ns for handle in handles)
                if turn != last_turn:
                    last_turn, turn_at = turn, now
                remaining = OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS - (
                    now - turn_at
                )
                if remaining <= 0:
                    diagnostics.update(
                        planning_lock_acquire_timeout_seconds=(
                            OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS
                        ),
                        timeout_boundary="planning_lock_wait",
                    )
                    timeout_exc = TimeoutError(
                        "OpenClaw planning lock wait timed out after "
                        f"{OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS:g}s: {path}"
                    )
                    timeout_exc.runtime_diagnostics = diagnostics  # type: ignore[attr-defined]
                    raise timeout_exc
                await asyncio.sleep(min(OPENCLAW_PLANNING_LOCK_POLL_SECONDS, remaining))

            if diagnostics["planning_lock_wait_seconds"] >= 1:
                _logger.info(
                    "[PLANNING] waited %.1fs for other Planning requests"
                    " task_execution_id=%s",
                    diagnostics["planning_lock_wait_seconds"],
                    getattr(runtime, "task_execution_id", None),
                )
            yield diagnostics
        finally:
            if held is not None:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            for handle in handles:
                handle.close()

    @staticmethod
    def _attach_planning_lock_diagnostics(
        result: Dict[str, Any],
        lock_diagnostics: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not lock_diagnostics:
            return result
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict):
            diagnostics.update(lock_diagnostics)
        result["_planning_lock_diagnostics"] = dict(lock_diagnostics)
        return result

    @staticmethod
    def _attach_planning_lock_exception_diagnostics(
        exc: Exception,
        lock_diagnostics: Dict[str, Any],
    ) -> None:
        if not lock_diagnostics:
            return
        diagnostics = getattr(exc, "runtime_diagnostics", None)
        if isinstance(diagnostics, dict):
            diagnostics.update(lock_diagnostics)
            return
        exc.runtime_diagnostics = dict(lock_diagnostics)  # type: ignore[attr-defined]

    @staticmethod
    def _should_try_direct_no_thinking_planning(
        runtime_service: Any, prompt_chars: int
    ) -> bool:
        if bool(getattr(runtime_service, "_disable_direct_planning", False)):
            _logger.info(
                "[PLANNING_DIRECT] skip: direct planning disabled for selected runtime"
            )
            return False
        if not settings.PLANNING_REPAIR_ENABLED:
            return False
        backend_metadata: Dict[str, Any] = {}
        get_backend_metadata = getattr(runtime_service, "get_backend_metadata", None)
        if callable(get_backend_metadata):
            try:
                backend_metadata = get_backend_metadata() or {}
            except Exception:
                backend_metadata = {}
        backend_name = str(backend_metadata.get("backend") or "").strip()
        if low_resource_single_model_enabled():
            runtime_model = str(backend_metadata.get("model_family") or "").strip()
            if not canonical_generation_chat_base_url(backend_name) or not (
                runtime_model
                or str(getattr(settings, "PLANNER_MODEL", "") or "").strip()
                or str(getattr(settings, "EXECUTION_MODEL", "") or "").strip()
            ):
                return False
        elif (
            not settings.PLANNING_REPAIR_BASE_URL.strip()
            or not settings.PLANNING_REPAIR_MODEL.strip()
        ):
            return False
        if prompt_chars > DIRECT_PLANNING_PROMPT_CHAR_CAP:
            _logger.info(
                "[PLANNING_DIRECT] skip: prompt_chars=%d > cap=%d",
                prompt_chars,
                DIRECT_PLANNING_PROMPT_CHAR_CAP,
            )
            return False
        local_openclaw_skip_threshold = int(
            getattr(settings, "PLANNING_DIRECT_SKIP_PROMPT_CHAR_THRESHOLD", 0) or 0
        )
        if (
            backend_name == "local_openclaw"
            and local_openclaw_skip_threshold > 0
            and prompt_chars >= local_openclaw_skip_threshold
        ):
            _logger.info(
                "[PLANNING_DIRECT] skip: local_openclaw prompt_chars=%d >= threshold=%d",
                prompt_chars,
                local_openclaw_skip_threshold,
            )
            return False
        if (
            backend_name == "direct_ollama"
            and not settings.PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA
        ):
            _logger.info(
                "[PLANNING_DIRECT] skip: direct no-thinking planning disabled "
                "for direct_ollama"
            )
            return False
        if backend_name not in {"local_openclaw", "direct_ollama"}:
            _logger.info(
                "[PLANNING_DIRECT] skip: backend_name=%r (not direct-capable)",
                backend_name,
            )
            return False
        return True

    @staticmethod
    def planning_generation_invocation_options(
        runtime_service: Any,
    ) -> Optional[RuntimeInvocationOptions]:
        """Return Planning's declared generation contract, if the backend needs it.

        The direct no-thinking planning route already bounds its own request,
        but it only admits ``local_openclaw``/``direct_ollama``.  On the
        chat-completions Planning backend the runtime call previously carried
        no invocation options at all, so the provider default (reasoning
        enabled, no completion budget) applied and reasoning consumed the whole
        generation before any Plan text was emitted (PHASE34-PNO1).  Planning
        declares the semantic requirement here; the adapter owns the wire
        translation.
        """

        backend_metadata: Dict[str, Any] = {}
        get_backend_metadata = getattr(runtime_service, "get_backend_metadata", None)
        if callable(get_backend_metadata):
            try:
                backend_metadata = get_backend_metadata() or {}
            except Exception:
                backend_metadata = {}
        backend_descriptor = getattr(runtime_service, "backend_descriptor", None)
        backend_name = str(
            getattr(backend_descriptor, "name", "")
            or backend_metadata.get("backend")
            or ""
        ).strip()
        if backend_name not in PLANNING_GENERATION_CONTRACT_BACKENDS:
            return None
        evidence_target = (
            planning_response_evidence_target_from_runtime(runtime_service)
            if settings.PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE
            else None
        )
        evidence_options = (
            {
                "provider_response_evidence_path": evidence_target[0],
                "provider_response_evidence_correlation_id": evidence_target[1],
            }
            if evidence_target is not None
            else {}
        )
        schema_options = {}
        if settings.PLANNING_JSON_SCHEMA_MODE_ENABLED:
            from app.services.orchestration.validation.validator import ValidatorService

            schema_options["response_schema"] = (
                ValidatorService._planning_response_json_schema()
            )
        return RuntimeInvocationOptions(
            reasoning_enabled=False,
            max_output_tokens=PLANNING_GENERATION_MAX_OUTPUT_TOKENS,
            output_policy_role=BackendRole.PLANNING.value,
            **evidence_options,
            **schema_options,
        )

    @classmethod
    def planning_generation_kwargs(cls, runtime_service: Any) -> Dict[str, Any]:
        """Runtime ``execute_task`` kwargs carrying Planning's generation contract.

        Empty for backends that do not take invocation options, so runtimes
        without an invocation-options parameter keep their exact call shape.
        """

        options = cls.planning_generation_invocation_options(runtime_service)
        if options is None:
            return {}
        return {"invocation_options": options}

    @staticmethod
    def _execution_capability_contract(
        *, runtime_service: Any, project_dir: Path
    ) -> str:
        from app.services.orchestration.validation.validator import ValidatorService

        return ValidatorService._render_planning_execution_capability_contract(
            runtime_service=runtime_service,
            project_dir=project_dir,
        )

    @classmethod
    def include_execution_capability_contract(
        cls, prompt: str, *, runtime_service: Any, project_dir: Path
    ) -> str:
        """Place the resolved executor contract before prompt content."""

        contract = cls._execution_capability_contract(
            runtime_service=runtime_service,
            project_dir=project_dir,
        )
        if not contract or "## EXECUTION CAPABILITY CONTRACT" in str(prompt or ""):
            return str(prompt or "")
        return f"{contract}\n\n{str(prompt or '')}"

    @staticmethod
    def planning_response_evidence_kwargs(runtime_service: Any) -> Dict[str, Any]:
        """Return an opt-in response evidence target for a Planning repair call."""

        if not settings.PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE:
            return {}
        target = planning_response_evidence_target_from_runtime(runtime_service)
        if target is None:
            return {}
        return {
            "provider_response_evidence_path": target[0],
            "provider_response_evidence_correlation_id": target[1],
        }

    @staticmethod
    def _provider_response_evidence_path(planning_result: Any) -> Optional[str]:
        if not isinstance(planning_result, dict):
            return None
        diagnostics = planning_result.get("runtime_diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = planning_result.get("diagnostics")
        if not isinstance(diagnostics, dict):
            return None
        evidence = diagnostics.get("provider_response_evidence")
        if not isinstance(evidence, dict):
            adapter_diagnostics = diagnostics.get("adapter_diagnostics")
            if isinstance(adapter_diagnostics, dict):
                evidence = adapter_diagnostics.get("provider_response_evidence")
        if not isinstance(evidence, dict) or not evidence.get("enabled"):
            return None
        path = str(evidence.get("path") or "").strip()
        return path or None

    @staticmethod
    def response_was_length_limited(result: Any) -> bool:
        """Whether the provider reported that its output limit ended the response."""

        if not isinstance(result, dict):
            return False
        return any(
            isinstance(diagnostics, dict)
            and diagnostics.get("finish_reason") == "length"
            for diagnostics in (
                result.get("diagnostics"),
                result.get("runtime_diagnostics"),
            )
        )

    @classmethod
    def record_planning_parse_evidence(
        cls,
        planning_result: Any,
        *,
        parse_metadata: Dict[str, Any],
        parsed_plan: Any = None,
    ) -> None:
        evidence_path = cls._provider_response_evidence_path(planning_result)
        if not evidence_path:
            return
        try:
            evidence = PlanningRepairResponseEvidence.load(evidence_path)
            evidence.record_planning_parse(
                status=str(parse_metadata.get("status") or "not_reached"),
                failure_category=parse_metadata.get("failure_category"),
                serialization_normalization_applied=bool(
                    parse_metadata.get("serialization_normalization_applied")
                ),
                normalized_structure=parsed_plan,
                normalized_sha256=parse_metadata.get("normalized_structure_sha256"),
                parser_strategy=parse_metadata.get("parser_strategy"),
            )
        except Exception as exc:
            _logger.debug(
                "[ORCHESTRATION] Planning parse evidence update unavailable: %s", exc
            )

    @classmethod
    def record_planning_validation_evidence(
        cls, planning_result: Any, *, plan_verdict: Any
    ) -> None:
        evidence_path = cls._provider_response_evidence_path(planning_result)
        if not evidence_path:
            return
        details = getattr(plan_verdict, "details", None) or {}
        schema = details.get("plan_schema") if isinstance(details, dict) else None
        schema = schema if isinstance(schema, dict) else None
        schema_result = None
        if schema is not None:
            schema_result = {
                "status": "passed" if schema.get("valid", True) else "failed",
                "errors": schema.get("errors") or [],
            }
        final_result = {
            "status": (
                "accepted" if getattr(plan_verdict, "accepted", False) else "rejected"
            ),
            "reasons": list(getattr(plan_verdict, "reasons", []) or []),
        }
        try:
            evidence = PlanningRepairResponseEvidence.load(evidence_path)
            evidence.record_plan_validation(
                schema_validation=schema_result,
                final_plan_validation=final_result,
            )
        except Exception as exc:
            _logger.debug(
                "[ORCHESTRATION] Planning validation evidence update unavailable: %s",
                exc,
            )

    @staticmethod
    def _is_no_model_output_planning_timeout(exc: Exception) -> bool:
        diagnostics = PlannerService._get_runtime_diagnostics(exc)
        if not diagnostics:
            return False
        if diagnostics.get("timed_out") is not True:
            return False
        stdout_chars = int(diagnostics.get("stdout_chars") or 0)
        stderr_has_model_content = diagnostics.get("stderr_contains_model_content")
        output_channel = str(diagnostics.get("output_channel_used") or "").lower()
        return (
            stdout_chars == 0
            and stderr_has_model_content is False
            and output_channel in {"", "none"}
        )

    @staticmethod
    def _monotonic() -> float:
        return time.monotonic()

    @classmethod
    async def _invoke_direct_no_thinking_planning(
        cls,
        runtime_service: Any,
        planning_prompt: str,
        *,
        timeout_budget_seconds: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        import time as _time

        backend_metadata: Dict[str, Any] = {}
        get_backend_metadata = getattr(runtime_service, "get_backend_metadata", None)
        if callable(get_backend_metadata):
            try:
                backend_metadata = get_backend_metadata() or {}
            except Exception:
                backend_metadata = {}
        backend_name = str(backend_metadata.get("backend") or "").strip()
        if low_resource_single_model_enabled():
            base_url = canonical_generation_chat_base_url(backend_name)
            api_key = canonical_generation_api_key(backend_name)
        else:
            base_url = settings.PLANNING_REPAIR_BASE_URL.rstrip("/")
            api_key = settings.PLANNING_REPAIR_API_KEY
        model = cls._direct_no_thinking_model(runtime_service)
        configured_direct_timeout = settings.PLANNING_REPAIR_TIMEOUT_SECONDS
        local_openclaw_timeout = int(
            getattr(settings, "PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS", 0) or 0
        )
        if backend_name == "local_openclaw" and local_openclaw_timeout > 0:
            configured_direct_timeout = local_openclaw_timeout
        direct_timeout = configured_direct_timeout
        if timeout_budget_seconds is not None:
            direct_timeout = max(1, min(direct_timeout, int(timeout_budget_seconds)))
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": planning_prompt}],
            "temperature": 0.0,
            "max_tokens": 2048,
            "stream": False,
            "think": False,
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        require_provider_input_bound(
            json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(
                "utf-8"
            ),
            stage="planning_direct",
            runtime_role="planning",
        )
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        provider_prompt_diagnostics = {
            "prompt_stage": "P6_PROVIDER_BOUND_PROMPT",
            "provider_bound_prompt_sha256_12": hashlib.sha256(
                planning_prompt.encode("utf-8")
            ).hexdigest()[:12],
            "provider_bound_prompt_chars": len(planning_prompt),
            "provider_bound_prompt_token_estimate": (len(planning_prompt) + 3) // 4,
            "provider_bound_prompt_token_estimator": "ceil_chars_div_4",
            "provider_invocation_kind": "direct_chat_completions",
            "provider_invocation_started": False,
            "provider_response_received": False,
        }
        evidence = None
        try:
            evidence = begin_planning_provider_evidence_from_runtime(
                runtime_service,
                prompt=planning_prompt,
                model=model,
                provider_endpoint_class=f"{base_url}/chat/completions",
                effective_timeout_seconds=direct_timeout,
                transport_timeout_seconds=direct_timeout,
                invocation_kind="direct_chat_completions",
                provider_api_streaming=False,
                partial_response_available_in_current_nonstreaming_path=False,
            )
            provider_prompt_diagnostics.update(evidence.metadata)
        except Exception as exc:
            _logger.warning(
                "[PLANNING_DIRECT] bounded provider evidence could not start: %s",
                exc,
            )

        started_at = _time.monotonic()
        _logger.info(
            "[PLANNING_DIRECT] attempting direct no-thinking planning url=%s model=%s"
            " prompt_chars=%d timeout=%ds",
            f"{base_url}/chat/completions",
            model,
            len(planning_prompt),
            direct_timeout,
        )

        response_state: Dict[str, Any] = {
            "received": False,
            "observed": {},
            "provider_request_correlation_id": None,
        }

        lease = admit_provider_request(
            getattr(runtime_service, "db", None),
            identity=getattr(runtime_service, "workflow_identity", None),
            stage="planning_direct",
            runtime_role=str(
                getattr(getattr(runtime_service, "backend_role", None), "value", None)
                or getattr(runtime_service, "backend_role", None)
                or "planning"
            ),
            timeout_seconds=direct_timeout,
            task_execution_id=getattr(runtime_service, "task_execution_id", None),
        )
        if lease.timeout_seconds is not None:
            direct_timeout = max(0.001, lease.timeout_seconds)

        async def _do_request() -> Optional[str]:
            async with httpx.AsyncClient(timeout=direct_timeout) as client:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                )
            response_state["received"] = True
            response_headers = getattr(resp, "headers", {}) or {}
            response_state["provider_request_correlation_id"] = response_headers.get(
                "x-request-id"
            ) or response_headers.get("request-id")
            resp.raise_for_status()
            body = resp.json()
            response_state["observed"] = inspect_chat_completion_response(body)
            lease.usage = response_state["observed"]["usage"]
            return PlannerService._extract_chat_completion_content(body)

        try:
            provider_prompt_diagnostics["provider_invocation_started"] = True
            output = await asyncio.wait_for(
                _do_request(), timeout=float(direct_timeout)
            )
        except asyncio.TimeoutError:
            lease.finish(ReservationStatus.TIMED_OUT, outcome_code="provider_timeout")
            if evidence is not None:
                provider_prompt_diagnostics.update(
                    evidence.fail(
                        asyncio.TimeoutError(),
                        response_received=bool(response_state["received"]),
                        partial_response_available=False,
                    )
                )
            _logger.warning(
                "[PLANNING_DIRECT] wall-clock timeout after %ds; falling back to runtime",
                direct_timeout,
            )
            return {
                "planning_direct": False,
                "runtime_diagnostics": dict(provider_prompt_diagnostics),
            }
        except asyncio.CancelledError:
            lease.finish(ReservationStatus.CANCELLED, outcome_code="cancelled_locally")
            raise
        except WorkflowResourceExhausted:
            raise
        except Exception as exc:
            if is_workflow_dispatch_refusal(exc):
                raise
            lease.finish(ReservationStatus.FAILED, outcome_code=type(exc).__name__)
            if evidence is not None:
                observed = response_state.get("observed") or {}
                provider_prompt_diagnostics.update(
                    evidence.fail(
                        exc,
                        response_received=bool(response_state["received"]),
                        visible_content=observed.get("visible_content"),
                        reasoning_content=observed.get("reasoning_content"),
                        usage=observed.get("usage"),
                        finish_reason=observed.get("finish_reason"),
                        provider_request_correlation_id=(
                            response_state.get("provider_request_correlation_id")
                            or observed.get("provider_request_correlation_id")
                        ),
                        partial_response_available=False,
                    )
                )
            _logger.warning(
                "[PLANNING_DIRECT] failed after %.1fs (%s: %s); falling back to runtime",
                _time.monotonic() - started_at,
                type(exc).__name__,
                str(exc)[:200],
            )
            return {
                "planning_direct": False,
                "runtime_diagnostics": dict(provider_prompt_diagnostics),
            }
        provider_prompt_diagnostics["provider_response_received"] = True
        observed = response_state.get("observed") or {}
        if not output.strip():
            lease.finish(
                ReservationStatus.FAILED, outcome_code="invalid_provider_output"
            )
            if evidence is not None:
                provider_prompt_diagnostics.update(
                    evidence.fail(
                        ValueError("provider response content is empty"),
                        response_received=True,
                        visible_content=observed.get("visible_content"),
                        reasoning_content=observed.get("reasoning_content"),
                        usage=observed.get("usage"),
                        finish_reason=observed.get("finish_reason"),
                        provider_request_correlation_id=(
                            response_state.get("provider_request_correlation_id")
                            or observed.get("provider_request_correlation_id")
                        ),
                        partial_response_available=False,
                    )
                )
            _logger.warning(
                "[PLANNING_DIRECT] empty output after %.1fs; falling back to runtime",
                _time.monotonic() - started_at,
            )
            return {
                "planning_direct": False,
                "runtime_diagnostics": dict(provider_prompt_diagnostics),
            }
        if evidence is not None:
            provider_prompt_diagnostics.update(
                evidence.complete(
                    visible_content=observed.get("visible_content") or output,
                    reasoning_content=observed.get("reasoning_content"),
                    usage=observed.get("usage"),
                    finish_reason=observed.get("finish_reason"),
                    provider_request_correlation_id=(
                        response_state.get("provider_request_correlation_id")
                        or observed.get("provider_request_correlation_id")
                    ),
                    partial_response_available=False,
                )
            )
        duration_seconds = _time.monotonic() - started_at
        lease.finish(ReservationStatus.COMPLETED, outcome_code="provider_completed")
        _logger.info(
            "[PLANNING_DIRECT] success planning_direct=True backend=direct_chat_completions"
            " duration=%.1fs output_chars=%d",
            duration_seconds,
            len(output),
        )
        return {
            "output": output,
            "planning_direct": True,
            "planning_backend": "direct_chat_completions",
            "direct_planning_seconds": round(duration_seconds, 3),
            "direct_planning_prompt_chars": len(planning_prompt),
            "direct_planning_timeout_seconds": direct_timeout,
            "runtime_diagnostics": dict(provider_prompt_diagnostics),
        }

    @classmethod
    async def _execute_task_with_planning_lock(
        cls,
        runtime_service: Any,
        prompt: str,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        direct_planning_state = kwargs.pop("direct_planning_state", None)
        if direct_planning_state is None:
            direct_planning_state = {}
        timeout_budget = kwargs.get("timeout_seconds")
        timeout_budget_seconds: Optional[float]
        if isinstance(timeout_budget, (int, float)) and timeout_budget > 0:
            timeout_budget_seconds = float(timeout_budget)
        else:
            timeout_budget_seconds = None

        should_try_direct = cls._should_try_direct_no_thinking_planning(
            runtime_service, len(prompt)
        )
        if should_try_direct and direct_planning_state.get("direct_unavailable"):
            _logger.info(
                "[PLANNING_DIRECT] skip: direct planning already unavailable in this planning phase"
            )
            should_try_direct = False

        if should_try_direct:
            direct_started_at = cls._monotonic()
            direct = await cls._invoke_direct_no_thinking_planning(
                runtime_service,
                prompt,
                timeout_budget_seconds=timeout_budget_seconds,
            )
            if direct is not None:
                if direct.get("planning_direct") is True:
                    return direct
                direct_diagnostics = direct.get("runtime_diagnostics") or {}
                if isinstance(direct_diagnostics, dict):
                    direct_planning_state.update(direct_diagnostics)
                    kwargs["diagnostic_metadata"] = {
                        **dict(kwargs.get("diagnostic_metadata") or {}),
                        "direct_route_attempted": True,
                        "direct_provider_prompt_observability": direct_diagnostics,
                    }
            direct_planning_state["direct_unavailable"] = True
            direct_planning_state["direct_unavailable_after_prompt_chars"] = len(prompt)
            if timeout_budget_seconds is not None:
                elapsed_seconds = cls._monotonic() - direct_started_at
                direct_planning_state["direct_elapsed_seconds"] = round(
                    elapsed_seconds, 3
                )
                remaining_seconds = timeout_budget_seconds - elapsed_seconds
                if remaining_seconds <= 0:
                    timeout_error = TimeoutError(
                        "Direct planning fallback budget exhausted before OpenClaw "
                        f"fallback could start after {elapsed_seconds:.1f}s"
                    )
                    timeout_error.runtime_diagnostics = dict(direct_planning_state)
                    raise timeout_error
                adjusted_timeout = max(1, int(remaining_seconds))
                if adjusted_timeout < int(timeout_budget_seconds):
                    kwargs = {**kwargs, "timeout_seconds": adjusted_timeout}
                    _logger.info(
                        "[PLANNING_DIRECT] fallback budget adjusted timeout=%ds "
                        "after direct_elapsed=%.1fs original_timeout=%ss",
                        adjusted_timeout,
                        elapsed_seconds,
                        timeout_budget,
                    )
        async with cls._openclaw_planning_lock_async(
            runtime_service
        ) as lock_diagnostics:
            try:
                runtime_kwargs = kwargs
                if "invocation_options" in runtime_kwargs:
                    try:
                        runtime_parameters = inspect.signature(
                            runtime_service.execute_task
                        ).parameters
                    except (AttributeError, TypeError, ValueError):
                        runtime_parameters = None
                    if runtime_parameters is None:
                        descriptor = getattr(
                            runtime_service, "backend_descriptor", None
                        )
                        accepts_options = getattr(
                            descriptor, "name", ""
                        ) == "openai_chat_completions" or (
                            type(runtime_service).__module__
                            == "app.services.agents.providers.openai_chat_adapter"
                            and type(runtime_service).__name__
                            == "OpenAIChatCompletionsRuntime"
                        )
                    else:
                        accepts_options = "invocation_options" in runtime_parameters
                        accepts_kwargs = any(
                            parameter.kind is inspect.Parameter.VAR_KEYWORD
                            for parameter in runtime_parameters.values()
                        )
                        accepts_options = accepts_options or accepts_kwargs
                    if not accepts_options:
                        runtime_kwargs = dict(runtime_kwargs)
                        runtime_kwargs.pop("invocation_options", None)
                result = await runtime_service.execute_task(prompt, **runtime_kwargs)
            except Exception as exc:
                cls._attach_planning_lock_exception_diagnostics(exc, lock_diagnostics)
                raise
            return cls._attach_planning_lock_diagnostics(result, lock_diagnostics)

    @staticmethod
    def model_capability_label(
        backend_name: Optional[str],
        model_family: Optional[str],
    ) -> str:
        backend = (backend_name or "").strip().lower()
        model = (model_family or "").strip().lower()
        if backend == "local_openclaw" and (
            model == "local"
            or "14b" in model
            or "q5_k_m" in model
            or "qwen2.5-coder" in model
        ):
            return "local_qwen_small_strict"
        if backend == "local_openclaw" and "qwen" in model:
            return "local_qwen_capable"
        if "gpt" in model:
            return "remote_structured_capable"
        return "standard"

    @staticmethod
    def looks_salvageable_planning_output(output_text: str) -> bool:
        """Heuristic for whether a failed planning response still contains useful plan content."""

        text = (output_text or "").strip()
        if not text:
            return False
        lowered = text.lower()
        if '"aborted": true' in lowered and "finalassistantvisibletext" not in lowered:
            return False
        planning_markers = (
            '"step_number"',
            '"commands"',
            '"expected_files"',
            '"description"',
            "finalassistantvisibletext",
            "```json",
            "| # | step |",
        )
        return any(
            marker in lowered for marker in planning_markers
        ) or lowered.startswith("[")

    @staticmethod
    def reports_timeout_or_overflow(
        planning_result: Dict[str, Any], output_text: str = ""
    ) -> bool:
        error_text = (planning_result.get("error") or "").lower()
        combined_text = f"{error_text}\n{(output_text or '').lower()}"
        retry_markers = (
            "context window exceeded",
            "request timed out before a response was generated",
            "timed out",
            "timeout",
        )
        return any(marker in combined_text for marker in retry_markers)

    _uses_background_process = staticmethod(_uses_background_process)
    _command_is_plain_english_file_instruction = staticmethod(
        _command_is_plain_english_file_instruction
    )
    _looks_like_safe_verification_command = staticmethod(
        _looks_like_safe_verification_command
    )
    _command_is_placeholder_only = staticmethod(_command_is_placeholder_only)
    _command_is_python_c_content_write = staticmethod(
        _command_is_python_c_content_write
    )
    _step_is_readonly_inspection = staticmethod(_step_is_readonly_inspection)
    _step_is_implementation_heavy = staticmethod(_step_is_implementation_heavy)
    _step_expected_files_are_structurally_empty = staticmethod(
        _step_expected_files_are_structurally_empty
    )

    @classmethod
    def sanitize_common_plan_issues(
        cls, plan: Optional[List[Dict[str, Any]]]
    ) -> List[Dict[str, Any]]:
        return _sanitize_common_plan_issues(plan)

    @staticmethod
    def find_immediate_repair_step_issues(
        plan: Optional[List[Dict[str, Any]]],
        project_dir: Optional[Path] = None,
        source_materialization: Any = None,
    ) -> Dict[str, List[int]]:
        from app.services.orchestration.validation.validator import ValidatorService

        issues: Dict[str, List[int]] = {
            "non_runnable_steps": [],
            "background_process_steps": [],
            "placeholder_only_steps": [],
            "weak_verification_steps": [],
            "prefer_typed_ops_steps": [],
            "stale_replace_ops_steps": [],
            "empty_replace_old_text_steps": [],
            "test_assertion_loss_ops_steps": [],
            "test_deletion_ops_steps": [],
            "fake_verification_artifact_steps": [],
        }
        for index, step in enumerate(plan or [], start=1):
            step_number = int(step.get("step_number") or index)
            commands = step.get("commands", []) or []
            expected_files = step.get("expected_files", []) or []
            ops = step.get("ops") or []
            has_file_ops = isinstance(ops, list) and any(
                operation_has_file_op_path(operation) for operation in ops
            )
            ops_only = has_file_ops and not any(
                str(command or "").strip() for command in commands
            )
            for command in commands:
                rendered = str(command or "").strip()
                lowered = rendered.lower()
                if lowered.startswith(PlannerService._NON_RUNNABLE_COMMAND_PREFIXES):
                    issues["non_runnable_steps"].append(step_number)
                    break
                if PlannerService._command_is_plain_english_file_instruction(rendered):
                    issues["non_runnable_steps"].append(step_number)
                    break
                if PlannerService._uses_background_process(rendered):
                    issues["background_process_steps"].append(step_number)
                    break
            if expected_files and PlannerService._step_is_implementation_heavy(step):
                if (
                    commands
                    and not PlannerService._step_expected_files_are_structurally_empty(
                        step
                    )
                    and all(
                        PlannerService._command_is_placeholder_only(command)
                        for command in commands
                    )
                ):
                    issues["placeholder_only_steps"].append(step_number)
                if (
                    not ops_only or step.get("verification") is not None
                ) and ValidatorService._verification_is_weak(step.get("verification")):
                    issues["weak_verification_steps"].append(step_number)
            # Flag commands that use python -c to write file content alongside
            # expected_files — these should use ops.write_file instead.
            if expected_files and any(
                PlannerService._command_is_python_c_content_write(str(cmd or ""))
                for cmd in commands
            ):
                issues["prefer_typed_ops_steps"].append(step_number)
            if project_dir and PlannerService._step_has_stale_replace_ops(
                step,
                Path(project_dir),
                source_materialization=source_materialization,
            ):
                issues["stale_replace_ops_steps"].append(step_number)
            if PlannerService._step_has_empty_replace_old_text_ops(step):
                issues["empty_replace_old_text_steps"].append(step_number)
            if project_dir and PlannerService._step_has_test_assertion_loss_ops(
                step, Path(project_dir)
            ):
                issues["test_assertion_loss_ops_steps"].append(step_number)
            if project_dir and PlannerService._step_deletes_existing_python_tests(
                step, Path(project_dir)
            ):
                issues["test_deletion_ops_steps"].append(step_number)
            if ValidatorService._step_uses_fake_verification_artifact(step):
                issues["fake_verification_artifact_steps"].append(step_number)
        return {key: sorted(set(value)) for key, value in issues.items() if value}

    @staticmethod
    def _step_has_empty_replace_old_text_ops(step: Dict[str, Any]) -> bool:
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() != "replace_in_file":
                continue
            if (
                classify_replace_operation(operation)
                is not ReplaceOperationMode.LEGACY_REPLACE
            ):
                continue
            old_present = "old" in operation or "old_text" in operation
            old_value = (
                operation.get("old")
                if "old" in operation
                else operation.get("old_text")
            )
            if not old_present or not isinstance(old_value, str) or not old_value:
                return True
        return False

    @staticmethod
    def _step_has_stale_replace_ops(
        step: Dict[str, Any],
        project_dir: Path,
        *,
        source_materialization: Any = None,
    ) -> bool:
        ops = step.get("ops") or []
        if not isinstance(ops, list):
            return False
        for operation in ops:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() != "replace_in_file":
                continue
            if (
                classify_replace_operation(operation)
                is not ReplaceOperationMode.LEGACY_REPLACE
            ):
                continue
            rel_path = _repair_relative_path(operation.get("path"))
            old_text = operation.get("old")
            if old_text is None:
                old_text = operation.get("old_text")
            if not rel_path or not isinstance(old_text, str) or not old_text:
                continue
            if source_materialization is not None:
                verdict = verify_replace_in_file(
                    source_materialization,
                    rel_path,
                    old_text,
                    project_dir,
                )
                if not verdict.verified:
                    return True
                continue
            path = (project_dir / rel_path).resolve()
            try:
                path.relative_to(project_dir.resolve())
            except ValueError:
                return True
            if not path.is_file():
                return True
            try:
                if path.stat().st_size > 500_000:
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return True
            if old_text not in content:
                return True
        return False

    @staticmethod
    def _step_has_test_assertion_loss_ops(
        step: Dict[str, Any], project_dir: Path
    ) -> bool:
        ops = step.get("ops") or []
        if not isinstance(ops, list):
            return False
        root = Path(project_dir).resolve()
        for operation in ops:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() != "write_file":
                continue
            rel_path = str(operation.get("path") or "").strip().lstrip("./")
            if not PlannerService._is_python_test_path(rel_path):
                continue
            new_content = operation.get("content")
            if not isinstance(new_content, str):
                continue
            path = (root / rel_path).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                return True
            if not path.is_file():
                continue
            try:
                if path.stat().st_size > 500_000:
                    continue
                old_content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return True
            old_count = PlannerService._python_test_assertion_count(old_content)
            new_count = PlannerService._python_test_assertion_count(new_content)
            if old_count > 0 and new_count < old_count:
                return True
        return False

    @staticmethod
    def _step_deletes_existing_python_tests(
        step: Dict[str, Any], project_dir: Path
    ) -> bool:
        ops = step.get("ops") or []
        if not isinstance(ops, list):
            return False
        root = Path(project_dir).resolve()
        for operation in ops:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() != "delete_file":
                continue
            rel_path = str(operation.get("path") or "").strip().lstrip("./")
            if not PlannerService._is_python_test_path(rel_path):
                continue
            path = (root / rel_path).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                return True
            if path.is_file():
                return True
        return False

    @staticmethod
    def _is_python_test_path(path_text: str) -> bool:
        normalized = str(path_text or "").replace("\\", "/").lstrip("./")
        return normalized.endswith(".py") and is_test_path(normalized)

    @staticmethod
    def _python_test_assertion_count(content: str) -> int:
        try:
            tree = ast.parse(str(content or ""))
        except SyntaxError:
            return 0
        count = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                count += 1
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr.startswith("assert")
            ):
                count += 1
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "raises"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "pytest"
            ):
                count += 1
        return count

    @staticmethod
    def stale_replace_repair_hints(
        plan: Optional[List[Dict[str, Any]]],
        project_dir: Path,
        *,
        max_hints: int = 2,
        max_excerpt_chars: int = 900,
    ) -> List[str]:
        hints: List[str] = []
        stale_by_path: dict[str, dict[str, Any]] = {}
        root = Path(project_dir).resolve()
        for index, step in enumerate(plan or [], start=1):
            if not isinstance(step, dict):
                break
            for operation_index, operation in enumerate(step.get("ops") or [], start=1):
                if not isinstance(operation, dict):
                    break
                if str(operation.get("op") or "").strip() != "replace_in_file":
                    continue
                if (
                    classify_replace_operation(operation)
                    is not ReplaceOperationMode.LEGACY_REPLACE
                ):
                    continue
                rel_path = _repair_relative_path(operation.get("path"))
                old_text = operation.get("old")
                if not rel_path or not isinstance(old_text, str) or not old_text:
                    continue
                path = (root / rel_path).resolve()
                try:
                    path.relative_to(root)
                except ValueError:
                    hints.append(
                        f"step {index} replace_in_file path escapes workspace: {rel_path}"
                    )
                    continue
                if not path.is_file():
                    hints.append(
                        f"step {index} replace_in_file target missing: {rel_path}"
                    )
                    continue
                try:
                    if path.stat().st_size > 500_000:
                        continue
                    content = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    hints.append(
                        f"step {index} replace_in_file target unreadable: {rel_path}"
                    )
                    continue
                if old_text in content:
                    continue
                excerpt = content[:max_excerpt_chars].replace("\n", "\\n")
                record = stale_by_path.setdefault(
                    rel_path,
                    {"excerpt": excerpt, "positions": []},
                )
                record["positions"].append((index, operation_index))
        for rel_path, record in stale_by_path.items():
            if len(hints) >= max_hints:
                break
            positions = record["positions"]
            if len(positions) == 1:
                prefix = (
                    f"step {positions[0][0]} op {positions[0][1]} "
                    "replace_in_file old text not found in "
                )
            else:
                rendered_positions = ", ".join(
                    f"(step={step_index}, op={operation_index})"
                    for step_index, operation_index in positions
                )
                prefix = (
                    "candidate operation positions "
                    f"[{rendered_positions}] share replace_in_file old text not found in "
                )
            ambiguity = (
                " Positional operation identity is unavailable for this path."
                if len(positions) > 1
                else ""
            )
            hints.append(
                f"{prefix}{rel_path}.{ambiguity} Use exact text from current file "
                "excerpt or choose a different operation. Current file excerpt: "
                f"{record['excerpt']}"
            )
        return hints

    @staticmethod
    def describe_planning_contract_violations(
        *,
        output_text: str = "",
        parse_success: Optional[bool] = None,
        strategy_info: str = "",
        plan_data: Any = None,
        extracted_plan: Optional[List[Dict[str, Any]]] = None,
        immediate_repair_issues: Optional[Dict[str, List[int]]] = None,
    ) -> List[str]:
        violations: List[str] = []
        text = str(output_text or "").strip()
        lowered = text.lower()
        if parse_success is False:
            if text.startswith("```") or "```json" in lowered:
                violations.append("markdown-wrapped JSON")
            elif text and not text.startswith(("[", "{")):
                violations.append("non-JSON prose")
            else:
                violations.append(f"json_parse_failed: {strategy_info[:160]}")
        if isinstance(plan_data, dict):
            if any(
                key in plan_data for key in ("payloads", "finalAssistantVisibleText")
            ):
                violations.append("OpenClaw wrapper fields instead of top-level plan")
            elif "steps" in plan_data or "plan" in plan_data:
                violations.append("object wrapper instead of top-level JSON array")
            else:
                violations.append("object instead of top-level JSON array")
        if isinstance(plan_data, list) and not plan_data:
            violations.append("empty JSON array")
        for index, step in enumerate(extracted_plan or [], start=1):
            if not isinstance(step, dict):
                violations.append(f"non-object step at position {index}")
                continue
            missing = [key for key in PLANNING_STEP_REQUIRED_KEYS if key not in step]
            allowed_step_keys = set(PLANNING_STEP_REQUIRED_KEYS)
            allowed_step_keys.update({"commands", "step_number", "rollback", "ops"})
            extra = [key for key in step.keys() if key not in allowed_step_keys]
            if missing:
                violations.append(
                    f"step {index} missing required keys: {', '.join(missing)}"
                )
            ops = step.get("ops")
            if "commands" not in step and not (isinstance(ops, list) and len(ops) > 0):
                violations.append(
                    f"step {index} missing required keys: commands or non-empty ops"
                )
            if extra:
                violations.append(f"step {index} has extra keys: {', '.join(extra)}")
        for issue_key, steps in (immediate_repair_issues or {}).items():
            if not steps:
                continue
            label = {
                "non_runnable_steps": "non-runnable pseudo-command",
                "background_process_steps": "background process command",
                "placeholder_only_steps": "placeholder-only implementation step",
                "weak_verification_steps": "weak verification command",
                "prefer_typed_ops_steps": "python -c content write should use ops.write_file",
                "stale_replace_ops_steps": "replace_in_file old text not found in workspace",
                "empty_replace_old_text_steps": "replace_in_file old text is empty or missing",
                "test_assertion_loss_ops_steps": "test rewrite would remove existing assertions",
                "test_deletion_ops_steps": "test file deletion requires explicit preservation review",
            }.get(issue_key, issue_key)
            violations.append(f"{label} in steps {steps[:5]}")
        return list(dict.fromkeys(violations))

    @staticmethod
    def _looks_like_timeout_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return "timed out" in message or "timeout" in message

    @staticmethod
    def maybe_load_workspace_plan(
        output_text: str,
        project_dir: Path,
        logger: logging.Logger,
    ) -> Optional[Any]:
        if not WORKSPACE_PLAN_REFERENCE_RE.search(str(output_text or "")):
            return None

        plan_path = project_dir / "plan.json"
        if not plan_path.is_file():
            logger.warning(
                "[ORCHESTRATION] Planner output referenced plan.json but no workspace file was found at %s",
                plan_path,
            )
            return None

        try:
            plan_text = plan_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning(
                "[ORCHESTRATION] Failed reading workspace plan file %s: %s",
                plan_path,
                exc,
            )
            return None

        if not plan_text:
            logger.warning(
                "[ORCHESTRATION] Workspace plan file %s was empty despite planner reference",
                plan_path,
            )
            return None

        try:
            parsed = json.loads(plan_text)
        except json.JSONDecodeError as exc:
            logger.warning(
                "[ORCHESTRATION] Workspace plan file %s was not valid JSON: %s",
                plan_path,
                exc,
            )
            return None

        logger.info(
            "[ORCHESTRATION] Recovered planning payload from workspace plan file %s",
            plan_path,
        )
        return parsed

    @staticmethod
    def _normalize_repair_json_array_output(output_text: str) -> Optional[str]:
        """Use the canonical Planning document parser for repair arrays."""
        from app.services.orchestration.validation.parsing import (
            parse_planning_json_document,
        )

        stripped = str(output_text or "").strip()
        if not stripped.startswith("```"):
            if not stripped.startswith("["):
                return None
            decoder = json.JSONDecoder()
            try:
                parsed, end_index = decoder.raw_decode(stripped)
                if not isinstance(parsed, list) or stripped[end_index:].strip():
                    return None
                return stripped[:end_index].strip()
            except json.JSONDecodeError:
                parsed_document = parse_planning_json_document(stripped)
                if (
                    parsed_document.success
                    and parsed_document.serialization_normalization_applied
                    and isinstance(parsed_document.parsed, list)
                ):
                    return json.dumps(parsed_document.parsed, ensure_ascii=False)
                return None

        match = re.match(
            r"^```(?:json)?\s*(?P<body>.*?)\s*```\s*.*$",
            stripped,
            flags=re.DOTALL,
        )
        if not match:
            return None

        body = match.group("body").strip()
        array_start = body.find("[")
        if array_start < 0:
            return None
        candidate = body[array_start:].strip()
        decoder = json.JSONDecoder()
        try:
            parsed, end_index = decoder.raw_decode(candidate)
            if not isinstance(parsed, list):
                return None
            return candidate[:end_index].strip()
        except json.JSONDecodeError:
            parsed_document = parse_planning_json_document(candidate)
            if (
                parsed_document.success
                and parsed_document.serialization_normalization_applied
                and isinstance(parsed_document.parsed, list)
            ):
                return json.dumps(parsed_document.parsed, ensure_ascii=False)
            return None

    @staticmethod
    async def _invoke_repair_prompt(
        runtime_service: Any,
        repair_prompt: str,
        repair_timeout: int,
        lock_diagnostics_out: Optional[Dict[str, Any]] = None,
        diagnostic_context: Optional[Dict[str, Any]] = None,
        allow_registry_fallback: bool = True,
        response_evidence_path: Optional[str] = None,
        response_evidence_correlation_id: Optional[str] = None,
        plan_response_schema: bool = True,
    ) -> Dict[str, Any]:
        from app.services.agents.agent_runtime import BackendRole, create_agent_runtime
        from app.services.execution.workflow_lifecycle import (
            propagate_workflow_identity,
        )

        if low_resource_single_model_enabled():
            # A single-model policy may retry only through the already
            # resolved identity; it never escapes to the parent's runtime.
            allow_registry_fallback = False

        db = getattr(runtime_service, "db", None)
        repair_runtime = None
        if db is not None:
            repair_runtime = create_agent_runtime(
                db,
                getattr(runtime_service, "session_id", None),
                getattr(runtime_service, "task_id", None),
                role=BackendRole.REPAIR,
            )
            for attribute in (
                "project_id",
                "task_execution_id",
                "execution_cwd_override",
            ):
                if hasattr(runtime_service, attribute) and hasattr(
                    repair_runtime, attribute
                ):
                    setattr(
                        repair_runtime,
                        attribute,
                        getattr(runtime_service, attribute),
                    )
            propagate_workflow_identity(
                runtime_service, repair_runtime, BackendRole.REPAIR
            )
            runtime_context = getattr(runtime_service, "runtime_executor_context", None)
            if runtime_context is not None and hasattr(
                repair_runtime, "bind_runtime_workspace"
            ):
                repair_runtime.bind_runtime_workspace(runtime_context)

        response_schema = None
        repair_descriptor = getattr(repair_runtime, "backend_descriptor", None)
        repair_backend = str(getattr(repair_descriptor, "name", "") or "").strip()
        if (
            plan_response_schema
            and settings.PLANNING_JSON_SCHEMA_MODE_ENABLED
            and repair_backend == "openai_chat_completions"
        ):
            from app.services.orchestration.validation.validator import ValidatorService

            response_schema = ValidatorService._planning_response_json_schema()
        invocation_options = planning_repair_invocation_options(
            timeout_seconds=float(repair_timeout),
            no_output_timeout_seconds=float(
                PlannerService._effective_planning_repair_no_output_timeout(
                    repair_timeout
                )
            ),
            max_output_tokens=2048,
            temperature=0.0,
            stream=False,
            response_schema=response_schema,
            provider_response_evidence_path=response_evidence_path,
            provider_response_evidence_correlation_id=response_evidence_correlation_id,
        )

        async def _invoke_registry_fallback(primary_error: Exception | None = None):
            """Preserve the pre-Stage-C repair fallback behind a role runtime."""

            fallback_runtime = runtime_service
            if getattr(runtime_service, "runtime_configuration", None) is not None:
                metadata = runtime_service.get_backend_metadata()
                fallback_backend = str(metadata.get("backend") or "").strip()
                if not fallback_backend:
                    if primary_error is not None:
                        raise primary_error
                    return {}
                fallback_runtime = create_agent_runtime(
                    db,
                    getattr(runtime_service, "session_id", None),
                    getattr(runtime_service, "task_id", None),
                    role=BackendRole.REPAIR,
                    backend_override=fallback_backend,
                )
                for attribute in (
                    "project_id",
                    "task_execution_id",
                    "execution_cwd_override",
                ):
                    if hasattr(runtime_service, attribute) and hasattr(
                        fallback_runtime, attribute
                    ):
                        setattr(
                            fallback_runtime,
                            attribute,
                            getattr(runtime_service, attribute),
                        )
                propagate_workflow_identity(
                    runtime_service, fallback_runtime, BackendRole.REPAIR
                )

            fallback_bound = False
            runtime_context = getattr(runtime_service, "runtime_executor_context", None)
            if (
                fallback_runtime is not runtime_service
                and runtime_context is not None
                and hasattr(fallback_runtime, "bind_runtime_workspace")
            ):
                fallback_runtime.bind_runtime_workspace(runtime_context)
                fallback_bound = True
            try:
                invoke_prompt = getattr(fallback_runtime, "invoke_prompt", None)
                if callable(invoke_prompt):
                    fallback_result = await invoke_prompt(
                        repair_prompt,
                        timeout_seconds=repair_timeout,
                        source_brain="local",
                        session_prefix="planning-repair",
                        isolate_workspace_context=False,
                        no_output_timeout_seconds=PlannerService._effective_planning_repair_no_output_timeout(
                            repair_timeout
                        ),
                    )
                else:
                    execute_task = getattr(fallback_runtime, "execute_task", None)
                    if not callable(execute_task):
                        raise RuntimeError(
                            "Planning repair fallback runtime has no invocation method"
                        )
                    fallback_result = await execute_task(
                        repair_prompt,
                        timeout_seconds=repair_timeout,
                    )
            except Exception as fallback_error:
                if primary_error is not None:
                    diagnostics = getattr(fallback_error, "runtime_diagnostics", None)
                    if not isinstance(diagnostics, dict):
                        diagnostics = {}
                    diagnostics["planning_repair_primary_error"] = (
                        f"{type(primary_error).__name__}: {str(primary_error)[:500]}"
                    )
                    fallback_error.runtime_diagnostics = diagnostics  # type: ignore[attr-defined]
                raise
            finally:
                if fallback_bound and hasattr(
                    fallback_runtime, "release_runtime_workspace_binding"
                ):
                    fallback_runtime.release_runtime_workspace_binding()

            fallback_result = dict(fallback_result or {})
            diagnostics = fallback_result.get("diagnostics")
            if not isinstance(diagnostics, dict):
                diagnostics = {}
            diagnostics["planning_repair_registry_fallback"] = True
            if primary_error is not None:
                diagnostics["planning_repair_primary_error"] = (
                    f"{type(primary_error).__name__}: {str(primary_error)[:500]}"
                )
            fallback_result["diagnostics"] = diagnostics
            return fallback_result

        async with PlannerService._release_runtime_binding_on_exit(
            repair_runtime
        ), PlannerService._openclaw_planning_lock_async(
            repair_runtime or runtime_service
        ) as lock_diagnostics, asyncio.timeout(
            # Entered last: waiting for other Tasks is not this request's time.
            repair_timeout
        ):
            if lock_diagnostics_out is not None:
                lock_diagnostics_out.update(lock_diagnostics)
            try:
                if repair_runtime is not None:
                    try:
                        result = await repair_runtime.invoke_prompt(
                            repair_prompt,
                            timeout_seconds=repair_timeout,
                            source_brain="local",
                            session_prefix="planning-repair",
                            isolate_workspace_context=False,
                            no_output_timeout_seconds=PlannerService._effective_planning_repair_no_output_timeout(
                                repair_timeout
                            ),
                            invocation_options=invocation_options,
                        )
                    finally:
                        if hasattr(repair_runtime, "release_runtime_workspace_binding"):
                            repair_runtime.release_runtime_workspace_binding()
                else:
                    # A few A0 unit seams provide only the pre-Stage-A runtime
                    # interface. Keep those seams abstract and provider-free;
                    # every production planner runtime is database-backed and
                    # therefore takes the role-owned branch above.
                    legacy_invoke_prompt = getattr(
                        runtime_service, "invoke_prompt", None
                    )
                    if callable(legacy_invoke_prompt):
                        result = await legacy_invoke_prompt(
                            repair_prompt,
                            timeout_seconds=repair_timeout,
                            source_brain="local",
                            session_prefix="planning-repair",
                            isolate_workspace_context=False,
                            no_output_timeout_seconds=PlannerService._effective_planning_repair_no_output_timeout(
                                repair_timeout
                            ),
                            invocation_options=invocation_options,
                        )
                    else:
                        legacy_execute_task = getattr(
                            runtime_service, "execute_task", None
                        )
                        if not callable(legacy_execute_task):
                            raise RuntimeError(
                                "Planning repair requires a database-backed "
                                "BackendRole.REPAIR runtime"
                            )
                        result = await legacy_execute_task(
                            repair_prompt,
                            timeout_seconds=repair_timeout,
                            invocation_options=invocation_options,
                        )
            except Exception as exc:
                PlannerService._attach_planning_lock_exception_diagnostics(
                    exc, lock_diagnostics
                )
                if is_workflow_dispatch_refusal(exc):
                    raise
                if repair_runtime is None or not allow_registry_fallback:
                    raise
                result = await _invoke_registry_fallback(exc)

            result = dict(result or {})
            if (
                allow_registry_fallback
                and repair_runtime is not None
                and not str(result.get("output") or "").strip()
            ):
                result = await _invoke_registry_fallback()
            if repair_runtime is not None:
                result.setdefault("status", "completed")
                result["planning_repair_runtime_role"] = BackendRole.REPAIR.value
                result["planning_repair_direct"] = False
                result["planning_repair_prompt_chars"] = len(repair_prompt or "")
                result["planning_repair_timeout_seconds"] = repair_timeout
                if diagnostic_context:
                    result.setdefault(
                        "planning_repair_diagnostic_context", diagnostic_context
                    )
            return PlannerService._attach_planning_lock_diagnostics(
                result, lock_diagnostics
            )

    @classmethod
    def request_correction(
        cls, *, runtime_service: Any, prompt: str, timeout_seconds: int
    ) -> Dict[str, Any]:
        """Send one Plan correction request; no retry and no fallback."""

        limit = cls._effective_planning_repair_timeout(timeout_seconds)
        evidence = cls.planning_response_evidence_kwargs(runtime_service)
        return dict(
            _run_coroutine_from_sync(
                cls._invoke_repair_prompt(
                    runtime_service,
                    prompt,
                    limit,
                    allow_registry_fallback=False,
                    response_evidence_path=evidence.get(
                        "provider_response_evidence_path"
                    ),
                    response_evidence_correlation_id=evidence.get(
                        "provider_response_evidence_correlation_id"
                    ),
                    # The answer names changed steps; it is not a Plan.
                    plan_response_schema=False,
                )
            )
            or {}
        )

    @staticmethod
    def normalize_plan_array_output(output_text: str) -> Optional[str]:
        return PlannerService._normalize_repair_json_array_output(output_text)

    @staticmethod
    def _effective_planning_repair_timeout(timeout_seconds: int) -> float:
        configured_timeout = float(
            getattr(settings, "PLANNING_REPAIR_TIMEOUT_SECONDS", 0)
            or PLANNING_REPAIR_TIMEOUT_SECONDS
        )
        return max(
            0.01,
            min(
                float(timeout_seconds or PLANNING_REPAIR_TIMEOUT_SECONDS),
                configured_timeout,
                float(PLANNING_REPAIR_TIMEOUT_SECONDS),
            ),
        )

    @staticmethod
    def _effective_planning_repair_no_output_timeout(repair_timeout: int) -> int:
        return max(
            1, min(int(repair_timeout), PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS)
        )

    @staticmethod
    def _direct_no_thinking_model(runtime_service: Any) -> str:
        configured_model = (settings.PLANNING_REPAIR_MODEL or "").strip()
        backend_metadata: Dict[str, Any] = {}
        get_backend_metadata = getattr(runtime_service, "get_backend_metadata", None)
        if callable(get_backend_metadata):
            try:
                backend_metadata = get_backend_metadata() or {}
            except Exception:
                backend_metadata = {}

        backend_name = str(backend_metadata.get("backend") or "").strip()
        runtime_model = str(backend_metadata.get("model_family") or "").strip()
        if low_resource_single_model_enabled():
            if runtime_model:
                return runtime_model
            return (
                str(getattr(settings, "PLANNER_MODEL", "") or "").strip()
                or str(getattr(settings, "EXECUTION_MODEL", "") or "").strip()
                or (
                    str(getattr(settings, "OLLAMA_AGENT_MODEL", "") or "").strip()
                    if backend_name == "direct_ollama"
                    else str(
                        getattr(settings, "PLANNING_DIRECT_MODEL", "") or ""
                    ).strip()
                )
            )
        if (
            backend_name == "direct_ollama"
            and configured_model
            and runtime_model
            and ":" in runtime_model
            and ":" not in configured_model
            and runtime_model.replace(":", "-", 1) == configured_model
        ):
            return runtime_model
        return configured_model

    @staticmethod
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
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            return "".join(parts)
        return ""

    @staticmethod
    def _get_runtime_diagnostics(exc: Exception) -> Dict[str, Any]:
        diagnostics = getattr(exc, "runtime_diagnostics", None)
        return diagnostics if isinstance(diagnostics, dict) else {}

    @classmethod
    def request_plan(
        cls,
        runtime_service: Any,
        task_description: str,
        project_dir: Path,
        timeout_seconds: int,
        logger: logging.Logger,
        emit_live: Any,
        *,
        knowledge_context: Any = None,
        validation_profile: Optional[str] = None,
        project_context: Optional[str] = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        read_only_observation: Any = None,
        intent_mode: str = "default",
    ) -> Dict[str, Any]:
        """The Planning request; a smaller one follows only a timeout."""

        def render(knowledge: Any, observation: Any, with_files: bool) -> str:
            return cls.include_execution_capability_contract(
                build_change_prompt(
                    task_description,
                    project_dir,
                    guidance=render_operator_guidance(project_context),
                    planner_contract=planner_contract,
                    intent_mode=intent_mode,
                    verification_only=str(validation_profile or "") == "verification",
                    knowledge_context=knowledge,
                    source_materialization=source_materialization,
                    observation=observation,
                    with_project_files=with_files,
                ),
                runtime_service=runtime_service,
                project_dir=project_dir,
            )

        def send(prompt: str, attempt: str, label: str, limit: int) -> Dict[str, Any]:
            timeout = min(timeout_seconds, limit)
            facts = {
                "planning_attempt": attempt,
                "planning_prompt_sha256": hashlib.sha256(
                    prompt.encode("utf-8")
                ).hexdigest(),
                "planning_prompt_chars": len(prompt),
                "planning_prompt_estimated_tokens": _estimate_prompt_tokens(prompt),
            }
            logger.info("[ORCHESTRATION] Planning request: %s", facts)
            emit_live(
                "INFO",
                f"[ORCHESTRATION] Planning request sent (timeout: {timeout}s)",
                metadata={
                    "phase": "planning",
                    "timeout_seconds": timeout,
                    "planner_grounding": planner_grounding_evidence(
                        planner_contract,
                        runtime_context={
                            "planning_attempt": attempt,
                            "project_dir": str(project_dir),
                            "validation_profile": validation_profile,
                        },
                        planner_prompt=prompt,
                    ),
                    **facts,
                },
            )
            return _run_coroutine_from_sync(
                cls._execute_task_with_planning_lock(
                    runtime_service,
                    prompt,
                    timeout_seconds=timeout,
                    reuse_task_session=False,
                    diagnostic_label=label,
                    diagnostic_metadata=facts,
                    direct_planning_state=planning_attempt_state,
                    **cls.planning_generation_kwargs(runtime_service),
                )
            )

        planning_attempt_state: Dict[str, Any] = {}
        # Source and Task text are never cut here; what only describes them
        # gives way before the request is refused for its size.
        for observation, with_files in (
            (read_only_observation, True),
            (read_only_observation, False),
            (None, False),
        ):
            prompt = render(knowledge_context, observation, with_files)
            if fits_provider_request(prompt):
                break
        try:
            return send(
                prompt, "initial", "MINIMAL_PLANNING", MINIMAL_PLANNING_TIMEOUT_SECONDS
            )
        except Exception as exc:
            if not cls._looks_like_timeout_error(exc):
                raise
            if cls._is_no_model_output_planning_timeout(exc):
                diagnostics = cls._get_runtime_diagnostics(exc)
                diagnostics["planning_failure_class"] = "planner_no_model_output"
                emit_live(
                    "ERROR",
                    "[ORCHESTRATION] Planning backend timed out without model "
                    "output; not asking again",
                    metadata={
                        "phase": "planning",
                        "reason": "planner_no_model_output",
                        "timeout_seconds": diagnostics.get("timeout_seconds"),
                        "duration_seconds": diagnostics.get("duration_seconds"),
                        "output_channel_used": diagnostics.get("output_channel_used"),
                        "stderr_contains_model_content": diagnostics.get(
                            "stderr_contains_model_content"
                        ),
                    },
                )
                raise
            logger.warning(
                "[ORCHESTRATION] Planning timed out; asking once more with less "
                "context: %s",
                str(exc)[:240],
            )
            return send(
                render(None, None, False),
                "after_timeout",
                "ULTRA_MINIMAL_PLANNING",
                ULTRA_MINIMAL_PLANNING_TIMEOUT_SECONDS,
            )
