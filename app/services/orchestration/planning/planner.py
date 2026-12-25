"""Planner-stage helpers for orchestration."""

from __future__ import annotations

import asyncio
import ast
from contextlib import asynccontextmanager, contextmanager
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from app.services.workspace.file_lock import fcntl
from ..policy import (
    MINIMAL_PLANNING_TIMEOUT_SECONDS,
    PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS,
    PLANNING_REPAIR_TIMEOUT_SECONDS,
    STRICT_JSON_RETRY_TIMEOUT_SECONDS,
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
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.planning_prompts import (
    PLANNING_VALID_MINIMAL_JSON_EXAMPLE,
    VERIFICATION_PROFILE_PLANNING_CONTRACT_LINE,
    build_minimal_planning_prompt as _build_minimal_planning_prompt,
    build_ultra_minimal_planning_prompt as _build_ultra_minimal_planning_prompt,
    render_task_checklist,
)
from app.services.orchestration.planning import repair_prompts
from app.services.orchestration.planning.repair_prompts import (
    PLANNING_REPAIR_COMPACT_MALFORMED_OUTPUT_CHARS,
    PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS,
    PLANNING_REPAIR_PROMPT_MAX_CHARS,
    REPAIR_PROMPT_MAX_CHARS,
    build_compact_planning_repair_prompt as _build_compact_planning_repair_prompt,
    build_planning_repair_prompt as _build_planning_repair_prompt,
    build_planning_repair_prompt_with_metadata as _build_planning_repair_prompt_with_metadata,
    compact_invalid_output_excerpt as _compact_invalid_output_excerpt,
    effective_repair_prompt_max_chars as _effective_repair_prompt_max_chars,
    render_repair_knowledge_block as _render_repair_knowledge_block,
)
from app.services.orchestration.planning.planner_contract_registry import (
    planner_grounding_evidence,
    render_planner_repair_contract_context,
)
from app.services.orchestration.planning.read_only_discovery import (
    render_discovery_observation,
)
from app.services.orchestration.planning.source_materialization import (
    describe_provider_visible_source,
    observed_candidate_paths,
)
from app.services.orchestration.planning.source_operation_verification import (
    verify_replace_in_file,
)
from app.services.orchestration.planning.repair_evidence import (
    record_pending_planning_repair_triplet,
)
from app.services.observability.planning_provider_evidence import (
    begin_planning_provider_evidence_from_runtime,
    inspect_chat_completion_response,
    PlanningRepairResponseEvidence,
    planning_response_evidence_target_from_runtime,
)
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
)
from app.services.project.index_service import (
    build_project_index,
    render_project_structure_capsule,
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

MINIMAL_PLANNING_PROMPT_TOKEN_DIAGNOSTIC_THRESHOLD = 6000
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
# would fail this Task, or cost it its better prompt, for merely waiting.
OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS = float(
    os.environ.get(
        "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS",
        str(MINIMAL_PLANNING_TIMEOUT_SECONDS),
    )
)
OPENCLAW_PLANNING_LOCK_POLL_SECONDS = float(
    os.environ.get("ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_POLL_SECONDS", "0.05")
)
STALE_REPLACE_REPAIR_DIAGNOSTIC_DIR = Path(
    "docs/roadmap/reports/runtime/planning-stale-replace-repair"
)
STALE_REPLACE_REPAIR_TIMEOUT_SECONDS = 120.0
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


def _repair_prompt_budget() -> int:
    """Planner-side repair budget, honouring a planner-level pinned cap.

    Compatibility tests pin ``PLANNING_REPAIR_PROMPT_MAX_CHARS`` on this module
    to exercise the oversized-prompt path, and that pin stays authoritative.
    The comparison is against the unpinned floor owned by ``repair_prompts`` so
    that pinning both planner aliases still resolves as a pin. Every other call
    resolves the Phase 32N-1 context-derived budget.
    """

    if PLANNING_REPAIR_PROMPT_MAX_CHARS < repair_prompts.REPAIR_PROMPT_MAX_CHARS:
        return PLANNING_REPAIR_PROMPT_MAX_CHARS
    return _effective_repair_prompt_max_chars()


def _repair_relative_path(value: Any) -> str:
    """Normalize an explicit current-directory prefix without losing dot dirs."""

    normalized = str(value or "").strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return Path(normalized).as_posix() if normalized else ""


def _compact_repair_observation_block(observation_block: str) -> str:
    """Keep bounded advisory facts when the fail-safe repair floor is tight.

    The canonical source projection owns source bytes.  Under the 8,000
    character fail-safe floor, the observation's structural outline can be
    discarded while its advisory identity, action, status and path facts stay
    useful to the repair provider.
    """

    keep_prefixes = (
        "## READ-ONLY OBSERVATION",
        "## DISCOVERY ACTION ",
        "This is bounded,",
        "It is advisory context only;",
        "action:",
        "status:",
        "reason:",
        "path:",
        "content:",
        "result_count:",
        "truncated:",
    )
    compact_lines = [
        line
        for line in observation_block.splitlines()
        if line.startswith(keep_prefixes)
        or (
            line.startswith("- ")
            and (
                "shown under CURRENT SOURCE MATERIALIZATION" in line
                or "source not shown:" in line
            )
        )
    ]
    return "\n".join(compact_lines)


def _repair_source_evidence(
    repair_prompt: str,
    *,
    entering_materialization: Any,
    builder_metadata: Any,
    read_only_observation: Any,
) -> Dict[str, Any]:
    """Durable record of the source evidence the repair provider actually received.

    The repair builder's internal materialization is listed separately and is
    never provider evidence unless its record was rendered (GRRC G1).
    """

    entering = describe_provider_visible_source(
        repair_prompt,
        entering_materialization,
        origin="entering_planning_materialization",
    )
    builder_files = (
        list(builder_metadata.get("files") or [])
        if isinstance(builder_metadata, dict)
        # P47-CORE-14: a builder given the attempt's canonical materialization
        # has no separate records; the entering records above are the source.
        and builder_metadata.get("role") != "planning_attempt_materialization"
        else []
    )
    builder = [
        {
            "origin": "repair_builder_materialization",
            "relative_path": item.get("relative_path"),
            "start_line": item.get("start_line"),
            "end_line": item.get("end_line"),
            "provider_visible": bool(item.get("provider_visible")),
            "suppression_reason": item.get("provider_suppression_reason"),
        }
        for item in builder_files
    ]
    provider_visible = [record for record in entering if record["provider_visible"]]
    provider_visible.extend(
        {
            "origin": "repair_builder_materialization",
            **{
                key: item.get(key)
                for key in (
                    "relative_path",
                    "status",
                    "expected",
                    "version_identity",
                    "content_hash",
                    "start_byte",
                    "end_byte",
                    "start_line",
                    "end_line",
                    "truncated",
                    "provider_rendering",
                    "provider_rendered_bytes",
                    "provider_rendered_sha256",
                )
            },
        }
        for item in builder_files
        if item.get("provider_visible")
    )
    observation_visible = "## READ-ONLY OBSERVATION" in repair_prompt
    observation: Optional[Dict[str, Any]] = None
    if read_only_observation is not None or observation_visible:
        content = getattr(read_only_observation, "content", None)
        observation = {
            "origin": "gr12_read_only_observation",
            "authority": "advisory",
            "provider_visible": observation_visible,
            "action": getattr(read_only_observation, "action", None),
            "status": getattr(read_only_observation, "status", None),
            "paths": list(getattr(read_only_observation, "paths", ()) or ()),
            "truncated": getattr(read_only_observation, "truncated", None),
            "content_sha256": (
                hashlib.sha256(content.encode("utf-8")).hexdigest()
                if isinstance(content, str)
                else None
            ),
        }
    return {
        "entering_materialization": entering,
        "builder_materialization": builder,
        "provider_visible_source": provider_visible,
        "provider_visible_source_paths": sorted(
            {str(record["relative_path"]) for record in provider_visible}
        ),
        "provider_visible_advisory_observation": observation,
    }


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


def _fits_provider_request(prompt: str) -> bool:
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
    @contextmanager
    def _openclaw_planning_lock():
        OPENCLAW_PLANNING_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with OPENCLAW_PLANNING_LOCK_PATH.open("a", encoding="utf-8") as handle:
            wait_started_at = time.monotonic()
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            lock_diagnostics = {
                "planning_lock_path": str(OPENCLAW_PLANNING_LOCK_PATH),
                "planning_lock_wait_seconds": round(
                    time.monotonic() - wait_started_at, 3
                ),
            }
            try:
                yield lock_diagnostics
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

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
    @asynccontextmanager
    async def _openclaw_planning_lock_async():
        OPENCLAW_PLANNING_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle = OPENCLAW_PLANNING_LOCK_PATH.open("a", encoding="utf-8")
        wait_started_at = time.monotonic()
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise

                elapsed = time.monotonic() - wait_started_at
                if elapsed >= OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS:
                    diagnostics = {
                        "planning_lock_path": str(OPENCLAW_PLANNING_LOCK_PATH),
                        "planning_lock_wait_seconds": round(elapsed, 3),
                        "planning_lock_acquire_timeout_seconds": (
                            OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS
                        ),
                        "timeout_boundary": "planning_lock_wait",
                    }
                    timeout_exc = TimeoutError(
                        "OpenClaw planning lock wait timed out after "
                        f"{OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS:g}s: "
                        f"{OPENCLAW_PLANNING_LOCK_PATH}"
                    )
                    timeout_exc.runtime_diagnostics = diagnostics  # type: ignore[attr-defined]
                    raise timeout_exc

                remaining = OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS - elapsed
                await asyncio.sleep(
                    min(OPENCLAW_PLANNING_LOCK_POLL_SECONDS, max(remaining, 0))
                )

            lock_diagnostics = {
                "planning_lock_path": str(OPENCLAW_PLANNING_LOCK_PATH),
                "planning_lock_wait_seconds": round(
                    time.monotonic() - wait_started_at, 3
                ),
            }
            try:
                yield lock_diagnostics
            finally:
                if acquired:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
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
        async with cls._openclaw_planning_lock_async() as lock_diagnostics:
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
    def select_prompt_profile(
        backend_name: Optional[str],
        model_family: Optional[str],
    ) -> str:
        backend = (backend_name or "").strip().lower()
        model = (model_family or "").strip().lower()
        capability = PlannerService.model_capability_label(backend, model)
        if backend == "local_openclaw" and capability == "local_qwen_small_strict":
            return "local_qwen_small_json_array"
        if backend == "local_openclaw" and ("qwen" in model or model == "local"):
            return "local_qwen_json_array"
        return "default"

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
    def apply_prompt_profile(prompt: str, prompt_profile: str = "default") -> str:
        if prompt_profile not in {
            "local_qwen_json_array",
            "local_qwen_small_json_array",
        }:
            return prompt

        # Rendered as bullets, not numbers: this block is appended to prompts
        # whose own rule lists already use 1..N, and numbered entries here
        # collided with different rules carrying the same numbers.
        profiled = (
            f"{prompt.rstrip()}\n\n"
            "Output discipline for this model:\n"
            "- Return only a JSON array of steps. Do not wrap it in an object.\n"
            "- Do not include `payloads`, `text`, `finalAssistantVisibleText`, markdown prose, or commentary.\n"
            "- The first non-whitespace character must be `[` and the last must be `]`.\n"
            "- Do not describe the file contents outside the JSON fields for each step.\n"
        )
        if prompt_profile == "local_qwen_small_json_array":
            profiled += (
                "- Use the smallest valid plan shape for the workflow profile; prefer 2-3 concrete steps over broad multi-step choreography.\n"
                "- Prefer typed `ops` for file writes. Use only verification forms admitted by the resolved execution capability contract; do not require a Python command for every implementation step.\n"
                "- Do not include speculative future files in `expected_files`; list only files materialized by typed ops or already present in the workspace.\n"
            )
        return profiled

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
    def should_retry_with_minimal_prompt(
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

    @staticmethod
    def should_start_with_minimal_prompt(
        task_prompt: str,
        project_context: str,
    ) -> bool:
        combined = f"{task_prompt or ''}\n{project_context or ''}"
        lowered_context = (project_context or "").lower()
        lowered_task = (task_prompt or "").lower()
        implementation_markers = (
            "set up",
            "setup",
            "build",
            "create",
            "implement",
            "frontend",
            "backend",
            "fastapi",
            "node.js",
            "react",
            "vite",
            "clean architecture",
        )
        dense_context_markers = (
            "hydrated baseline sources available directly in this workspace",
            "canonical baseline available",
            "earlier ordered tasks already completed and can be reused",
            "promoted workspaces already accepted into the project baseline",
        )
        compact_task_markers = (
            "regression test",
            "test suite",
            "integration test",
            "spec file",
            "unit test",
            "inspection",
            "analyze",
            "review",
        )
        task_looks_implementation_heavy = any(
            marker in lowered_task for marker in implementation_markers
        )
        return (
            len(combined) > 8000
            or len(project_context or "") > 3500
            or any(marker in lowered_context for marker in dense_context_markers)
            or (
                any(marker in lowered_task for marker in compact_task_markers)
                and not task_looks_implementation_heavy
            )
        )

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
    def stale_replace_fallback_hints(
        plan: Optional[List[Dict[str, Any]]],
        project_dir: Path,
        *,
        max_hints: int = 2,
        max_excerpt_chars: int = 1200,
    ) -> List[str]:
        hints: List[str] = []
        root = Path(project_dir).resolve()
        for index, step in enumerate(plan or [], start=1):
            if len(hints) >= max_hints or not isinstance(step, dict):
                break
            for operation_index, operation in enumerate(step.get("ops") or [], start=1):
                if len(hints) >= max_hints or not isinstance(operation, dict):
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
                        "patch_strategy_fallback_required: "
                        f"step {index} op {operation_index} target escapes workspace ({rel_path}); "
                        "do not retry this replace_in_file operation"
                    )
                    continue
                if not path.is_file():
                    hints.append(
                        "patch_strategy_fallback_required: "
                        f"step {index} op {operation_index} replace_in_file target missing: {rel_path}; "
                        "do not retry this replace_in_file operation"
                    )
                    continue
                try:
                    if path.stat().st_size > 500_000:
                        continue
                    content = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    hints.append(
                        "patch_strategy_fallback_required: "
                        f"step {index} op {operation_index} replace_in_file target unreadable: {rel_path}; "
                        "do not retry this replace_in_file operation"
                    )
                    continue
                if old_text in content:
                    continue
                excerpt = content[:max_excerpt_chars].replace("\n", "\\n")
                test_preservation = (
                    " If this is a test file, preserve existing tests and assertion "
                    "intent; do not replace assertions with pass, stubs, or tautologies."
                    if "/test" in f"/{rel_path}" or rel_path.endswith("_test.py")
                    else ""
                )
                hints.append(
                    "patch_strategy_fallback_required: "
                    f"step {index} op {operation_index} replace_in_file old text not found in "
                    f"{rel_path}. Exact-text patching is exhausted for this target; "
                    "do not emit another replace_in_file for the same missing old "
                    "text or same target. Use ops.write_file with complete preserved "
                    "file content grounded in the current excerpt. write_file.content "
                    "must be a JSON string; escape newline characters as \\n; do not "
                    "use raw triple-quoted Python blocks; do not place bare multiline "
                    "code outside JSON string quotes; the output must remain a valid "
                    "JSON array."
                    f"{test_preservation} Current file excerpt: {excerpt}"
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
    def build_minimal_planning_prompt(
        task_description: str,
        project_dir: Path,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        knowledge_context: Any = None,
        project_structure_capsule: Optional[str] = None,
        validation_profile: Optional[str] = None,
        project_context: Optional[str] = None,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        read_only_observation: Any = None,
        intent_mode: str = "default",
    ) -> str:
        candidate_paths = observed_candidate_paths(read_only_observation)
        prompt = _build_minimal_planning_prompt(
            task_description,
            project_dir,
            prompt_profile=prompt_profile,
            workflow_profile=workflow_profile,
            workflow_phases=workflow_phases,
            workspace_has_existing_files=workspace_has_existing_files,
            knowledge_context=knowledge_context,
            project_structure_capsule=project_structure_capsule,
            validation_profile=validation_profile,
            project_context=project_context,
            workspace_identity=workspace_identity,
            planner_contract=planner_contract,
            source_materialization=source_materialization,
            additional_candidate_paths=candidate_paths,
            apply_prompt_profile=PlannerService.apply_prompt_profile,
            intent_mode=intent_mode,
        )
        if source_materialization is not None:
            prompt += "\n\n" + source_materialization.to_prompt_block(
                provider_safe=True,
                additional_candidate_paths=candidate_paths,
            )
        discovery_block = render_discovery_observation(
            read_only_observation, source_materialization
        )
        if discovery_block:
            prompt += "\n\n" + discovery_block
        checklist = render_task_checklist(task_description)
        return f"{prompt}\n\n{checklist}" if checklist else prompt

    @staticmethod
    def build_ultra_minimal_planning_prompt(
        task_description: str,
        project_dir: Path,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        validation_profile: Optional[str] = None,
        project_context: Optional[str] = None,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        read_only_observation: Any = None,
        intent_mode: str = "default",
    ) -> str:
        candidate_paths = observed_candidate_paths(read_only_observation)
        prompt = _build_ultra_minimal_planning_prompt(
            task_description,
            project_dir,
            prompt_profile=prompt_profile,
            workflow_profile=workflow_profile,
            workflow_phases=workflow_phases,
            workspace_has_existing_files=workspace_has_existing_files,
            validation_profile=validation_profile,
            project_context=project_context,
            workspace_identity=workspace_identity,
            planner_contract=planner_contract,
            source_materialization=source_materialization,
            additional_candidate_paths=candidate_paths,
            apply_prompt_profile=PlannerService.apply_prompt_profile,
            intent_mode=intent_mode,
        )
        if source_materialization is not None:
            prompt += "\n\n" + source_materialization.to_prompt_block(
                provider_safe=True,
                additional_candidate_paths=candidate_paths,
            )
        discovery_block = render_discovery_observation(
            read_only_observation, source_materialization
        )
        if discovery_block:
            prompt += "\n\n" + discovery_block
        return prompt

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
    def _build_repair_prompt_budget_error(
        *,
        repair_prompt_chars: int,
        malformed_output_chars: int,
        validation_error_chars: int,
        knowledge_context_chars: int,
    ) -> str:
        return (
            "Planning repair prompt exceeded safe budget "
            f"({repair_prompt_chars} > {_repair_prompt_budget()} chars). "
            "Repair prompts may include only malformed output, validation error, "
            "schema guidance, and small knowledge references. "
            f"Components: malformed_output={malformed_output_chars}, "
            f"validation_error={validation_error_chars}, "
            f"knowledge_context={knowledge_context_chars}."
        )

    @staticmethod
    def _is_stale_replace_repair_reason(reason: str) -> bool:
        return str(reason or "").startswith("post_repair_stale_replace_fallback")

    @staticmethod
    def _is_first_pass_stale_replace_repair_reason(reason: str) -> bool:
        reason_text = str(reason or "")
        return (
            reason_text.startswith("plan_contains_immediate_repair_issues")
            and "replace_in_file old text not found" in reason_text
        )

    @classmethod
    def _planning_repair_timeout_margin_reason(cls, reason: str) -> Optional[str]:
        if cls._is_stale_replace_repair_reason(reason):
            return "post_repair_stale_replace_fallback"
        if cls._is_first_pass_stale_replace_repair_reason(reason):
            return "first_pass_stale_replace_old_text"
        return None

    @staticmethod
    def _stale_replace_repair_diagnostic_path(prompt_hash: str) -> Path:
        return STALE_REPLACE_REPAIR_DIAGNOSTIC_DIR / prompt_hash

    @classmethod
    def _capture_stale_replace_repair_prompt(
        cls,
        *,
        repair_prompt: str,
        reason: str,
        session_id: Optional[int],
        task_id: Optional[int],
        repair_attempt_number: int,
        repair_prompt_build_seconds: float,
        malformed_output_chars: int,
        validation_error_chars: int,
        knowledge_context_chars: int,
        includes_project_context: bool,
        includes_non_project_context: bool,
    ) -> Dict[str, Any]:
        prompt_hash = hashlib.sha256(
            str(repair_prompt or "").encode("utf-8")
        ).hexdigest()[:12]
        diagnostic_dir = cls._stale_replace_repair_diagnostic_path(prompt_hash)
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(diagnostic_dir, 0o777)

        prompt_path = diagnostic_dir / f"planning_repair_prompt_{prompt_hash}.txt"
        metadata_path = diagnostic_dir / "prompt_metadata.json"
        prompt_path.write_text(repair_prompt, encoding="utf-8")
        metadata = {
            "kind": "planning_stale_replace_repair_prompt",
            "prompt_sha256_12": prompt_hash,
            "prompt_chars": len(repair_prompt or ""),
            "session_id": session_id,
            "task_id": task_id,
            "repair_attempt_number": repair_attempt_number,
            "repair_reason": str(reason or "")[:1000],
            "repair_prompt_build_seconds": round(repair_prompt_build_seconds, 3),
            "malformed_output_chars": malformed_output_chars,
            "validation_error_chars": validation_error_chars,
            "knowledge_context_chars": knowledge_context_chars,
            "includes_project_context": includes_project_context,
            "includes_non_project_context": includes_non_project_context,
            "captured_at": datetime.now(UTC).isoformat(),
            "prompt_path": str(prompt_path),
        }
        metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        os.chmod(prompt_path, 0o666)
        os.chmod(metadata_path, 0o666)
        return {
            "prompt_sha256_12": prompt_hash,
            "diagnostic_dir": str(diagnostic_dir),
            "prompt_path": str(prompt_path),
            "metadata_path": str(metadata_path),
        }

    @classmethod
    def _write_stale_replace_repair_gateway_diagnostic(
        cls,
        prompt_hash: str,
        filename: str,
        payload: Dict[str, Any],
    ) -> None:
        diagnostic_dir = cls._stale_replace_repair_diagnostic_path(prompt_hash)
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(diagnostic_dir, 0o777)
        path = diagnostic_dir / filename
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(path, 0o666)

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
    def _record_repair_provider_evidence_contract(
        evidence_path: Optional[str],
        *,
        status: str,
        input_content: str,
        normalized_content: Optional[str] = None,
        reason: Optional[str] = None,
        fenced: Optional[bool] = None,
    ) -> None:
        """Append the Planner boundary verdict without changing its decision."""

        if not evidence_path:
            return
        try:
            evidence = PlanningRepairResponseEvidence.load(evidence_path)
            evidence.record_planner_contract(
                status=status,
                input_content=input_content,
                normalized_content=normalized_content,
                reason=reason,
                fenced=fenced,
            )
        except Exception as exc:
            _logger.debug(
                "[ORCHESTRATION] Planning repair response evidence verdict unavailable: %s",
                exc,
            )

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
        ), PlannerService._openclaw_planning_lock_async() as lock_diagnostics:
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
    def repair_operations(
        cls,
        *,
        runtime_service: Any,
        repair_prompt: str,
        timeout_seconds: int,
    ) -> Dict[str, Any]:
        """Execute one operation-repair request with no retry or fallback call."""

        repair_timeout = cls._effective_planning_repair_timeout(timeout_seconds)
        started_at = time.monotonic()
        result = _run_coroutine_from_sync(
            asyncio.wait_for(
                cls._invoke_repair_prompt(
                    runtime_service,
                    repair_prompt,
                    repair_timeout,
                    allow_registry_fallback=False,
                    # The answer is a repairs object, not a Plan array.
                    plan_response_schema=False,
                ),
                timeout=repair_timeout,
            )
        )
        result = dict(result or {})
        result["operation_repair_provider_call_count"] = 1
        result["operation_repair_prompt_chars"] = len(repair_prompt)
        result["operation_repair_prompt_estimated_tokens"] = max(
            0, (len(repair_prompt) + 3) // 4
        )
        result["operation_repair_elapsed_seconds"] = round(
            time.monotonic() - started_at, 3
        )
        return result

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

    @classmethod
    def _effective_planning_repair_timeout_for_reason(
        cls, timeout_seconds: int, reason: str
    ) -> float:
        if cls._planning_repair_timeout_margin_reason(reason):
            return STALE_REPLACE_REPAIR_TIMEOUT_SECONDS
        return cls._effective_planning_repair_timeout(timeout_seconds)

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

    @staticmethod
    def _repair_invocation_diagnostics(
        runtime_service: Any, repair_prompt: str, timeout_seconds: float
    ) -> Dict[str, Any]:
        """Return bounded provider metadata safe to retain with timeout evidence."""

        metadata: Dict[str, Any] = {}
        get_backend_metadata = getattr(runtime_service, "get_backend_metadata", None)
        if callable(get_backend_metadata):
            try:
                metadata = get_backend_metadata() or {}
            except Exception:
                metadata = {}
        backend = str(metadata.get("backend") or "").strip() or None
        model = str(metadata.get("model_family") or "").strip() or None
        endpoint = None
        if backend == "local_openclaw":
            endpoint = str(getattr(settings, "OPENCLAW_GATEWAY_URL", "") or "")
        elif backend == "openai_chat_completions":
            endpoint = str(
                getattr(settings, "PLANNING_REPAIR_BASE_URL", "")
                or getattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "")
                or getattr(settings, "OPENAI_BASE_URL", "")
                or ""
            ).rstrip("/")
            if endpoint and not endpoint.endswith("/chat/completions"):
                endpoint = f"{endpoint}/chat/completions"
        elif backend == "direct_ollama":
            endpoint = str(
                getattr(settings, "PLANNING_REPAIR_BASE_URL", "")
                or getattr(settings, "OLLAMA_BASE_URL", "")
                or ""
            )
        runtime_configuration = metadata.get("runtime_configuration")
        if isinstance(runtime_configuration, dict):
            endpoint = str(
                runtime_configuration.get("endpoint")
                or runtime_configuration.get("base_url")
                or endpoint
                or ""
            )
        prompt_estimate = max(0, (len(repair_prompt or "") + 3) // 4)
        capabilities = metadata.get("capabilities")
        context_window = (
            capabilities.get("max_context_tokens")
            if isinstance(capabilities, dict)
            else None
        )
        return {
            "provider_backend": backend,
            "provider_model": model,
            "provider_endpoint": endpoint or None,
            "repair_prompt_chars": len(repair_prompt or ""),
            "repair_prompt_estimated_tokens": prompt_estimate,
            "repair_context_estimated_tokens": prompt_estimate,
            "provider_context_window_tokens": context_window,
            "repair_timeout_seconds": float(timeout_seconds),
        }

    @classmethod
    def _is_no_output_repair_timeout(cls, exc: Exception) -> bool:
        diagnostics = cls._get_runtime_diagnostics(exc)
        if diagnostics.get("no_output_timeout") is True:
            return True
        if diagnostics.get("timeout_boundary") == "repair_no_output":
            return True
        message = str(exc).lower()
        return "no output" in message and "openclaw" in message

    @classmethod
    def build_planning_repair_prompt(
        cls,
        task_description: str,
        malformed_output: str,
        project_dir: Path,
        rejection_reasons: Optional[List[str]] = None,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        knowledge_context: Any = None,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
    ) -> str:
        del workflow_profile, workflow_phases, workspace_has_existing_files
        grounding_block = render_planner_repair_contract_context(planner_contract)
        effective_guidance_block = "\n\n".join(
            block for block in (grounding_block, "") if block
        )
        return _build_planning_repair_prompt(
            task_description=task_description,
            malformed_output=malformed_output,
            project_dir=project_dir,
            rejection_reasons=rejection_reasons,
            prompt_profile=prompt_profile,
            apply_prompt_profile=PlannerService.apply_prompt_profile,
            knowledge_context=knowledge_context,
            workspace_identity=workspace_identity,
            guidance_block=effective_guidance_block,
            project_structure_capsule=cls._build_project_structure_capsule(project_dir),
        )

    @classmethod
    def build_planning_repair_prompt_with_metadata(
        cls,
        task_description: str,
        malformed_output: str,
        project_dir: Path,
        rejection_reasons: Optional[List[str]] = None,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        knowledge_context: Any = None,
        guidance_block: str = "",
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
    ):
        del workflow_profile, workflow_phases, workspace_has_existing_files
        grounding_block = render_planner_repair_contract_context(planner_contract)
        effective_guidance_block = "\n\n".join(
            block for block in (grounding_block, guidance_block) if block
        )
        return _build_planning_repair_prompt_with_metadata(
            source_materialization=source_materialization,
            task_description=task_description,
            malformed_output=malformed_output,
            project_dir=project_dir,
            rejection_reasons=rejection_reasons,
            prompt_profile=prompt_profile,
            apply_prompt_profile=PlannerService.apply_prompt_profile,
            knowledge_context=knowledge_context,
            workspace_identity=workspace_identity,
            project_structure_capsule=cls._build_project_structure_capsule(project_dir),
            guidance_block=effective_guidance_block,
        )

    @staticmethod
    def build_compact_planning_repair_prompt(
        malformed_output: str,
        rejection_reasons: Optional[List[str]] = None,
        prompt_profile: str = "default",
        guidance_block: str = "",
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        task_description: str = "",
        project_dir: Path | None = None,
        source_materialization: Any = None,
    ) -> str:
        grounding_block = render_planner_repair_contract_context(planner_contract)
        effective_guidance_block = "\n\n".join(
            block for block in (grounding_block, guidance_block) if block
        )
        return _build_compact_planning_repair_prompt(
            malformed_output=malformed_output,
            rejection_reasons=rejection_reasons,
            prompt_profile=prompt_profile,
            apply_prompt_profile=PlannerService.apply_prompt_profile,
            guidance_block=effective_guidance_block,
            workspace_identity=workspace_identity,
            project_dir=project_dir,
            source_materialization=source_materialization,
            task_description=task_description,
        )

    @staticmethod
    def _build_project_structure_capsule(project_dir: Path) -> str:
        try:
            return render_project_structure_capsule(build_project_index(project_dir))
        except Exception:
            return ""

    @classmethod
    def retry_with_minimal_prompt(
        cls,
        runtime_service: Any,
        task_description: str,
        project_dir: Path,
        timeout_seconds: int,
        logger: logging.Logger,
        emit_live: Any,
        reason: str,
        rejection_reasons: Optional[List[str]] = None,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        knowledge_context: Any = None,
        validation_profile: Optional[str] = None,
        project_context: Optional[str] = None,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        read_only_observation: Any = None,
        intent_mode: str = "default",
    ) -> Dict[str, Any]:
        can_store_retry_guard = hasattr(runtime_service, "__dict__")
        if can_store_retry_guard:
            if getattr(runtime_service, "_minimal_prompt_retry_used", False):
                raise RuntimeError(
                    "Minimal planning retry already attempted for this runtime"
                )
            setattr(runtime_service, "_minimal_prompt_retry_used", True)

        minimal_first = reason == "dense_planning_context"
        logger.warning(
            (
                "[ORCHESTRATION] Planning context selected minimal prompt first"
                if minimal_first
                else "[ORCHESTRATION] Planning output was not machine-parseable; retrying with minimal prompt"
            )
            + f" ({reason})"
        )
        minimal_timeout_limit = (
            MINIMAL_PLANNING_TIMEOUT_SECONDS
            if minimal_first
            else STRICT_JSON_RETRY_TIMEOUT_SECONDS
        )
        minimal_timeout = min(timeout_seconds, minimal_timeout_limit)
        retry_message = (
            "[ORCHESTRATION] Planning context is dense; starting minimal prompt attempt"
            if minimal_first
            else "[ORCHESTRATION] Planning output needed a strict JSON retry; starting minimal prompt attempt"
        )
        advisory = {
            "project_structure_capsule": PlannerService._build_project_structure_capsule(
                project_dir
            ),
            "read_only_observation": read_only_observation,
        }
        minimal_prompt = ""
        for dropped in ("", *advisory):
            # Source and Task text are never cut here; what only describes them
            # gives way before the request is refused for its size.
            if minimal_prompt and _fits_provider_request(minimal_prompt):
                break
            if dropped:
                # An empty capsule stays empty; None would build it again.
                advisory[dropped] = (
                    "" if dropped == "project_structure_capsule" else None
                )
            minimal_prompt = cls.include_execution_capability_contract(
                cls.build_minimal_planning_prompt(
                    task_description,
                    project_dir,
                    prompt_profile=prompt_profile,
                    workflow_profile=workflow_profile,
                    workflow_phases=workflow_phases,
                    workspace_has_existing_files=workspace_has_existing_files,
                    knowledge_context=knowledge_context,
                    validation_profile=validation_profile,
                    project_context=project_context,
                    workspace_identity=workspace_identity,
                    planner_contract=planner_contract,
                    source_materialization=source_materialization,
                    intent_mode=intent_mode,
                    **advisory,
                ),
                runtime_service=runtime_service,
                project_dir=project_dir,
            )
        minimal_prompt_chars = len(minimal_prompt)
        minimal_prompt_estimated_tokens = _estimate_prompt_tokens(minimal_prompt)
        ultra_dense_planning_context = (
            minimal_prompt_estimated_tokens
            > MINIMAL_PLANNING_PROMPT_TOKEN_DIAGNOSTIC_THRESHOLD
        )
        minimal_prompt_diagnostics = {
            # Provenance of the prompt actually sent on this path; the
            # assembled-prompt ref emitted by planning_flow describes a prompt
            # that is not sent once the minimal path is selected.
            "planning_prompt_builder": "minimal_planning_prompt",
            "planning_prompt_profile": prompt_profile,
            "planning_prompt_sha256": hashlib.sha256(
                minimal_prompt.encode("utf-8")
            ).hexdigest(),
            "minimal_prompt_chars": minimal_prompt_chars,
            "minimal_prompt_estimated_tokens": minimal_prompt_estimated_tokens,
            "minimal_prompt_token_threshold": (
                MINIMAL_PLANNING_PROMPT_TOKEN_DIAGNOSTIC_THRESHOLD
            ),
            "ultra_dense_planning_context": ultra_dense_planning_context,
            "prompt_stage": "P2_SELECTED_PROMPT",
        }
        logger.warning(
            "[ORCHESTRATION] Minimal planning prompt size diagnostics "
            "(chars=%s estimated_tokens=%s threshold=%s ultra_dense=%s)",
            minimal_prompt_chars,
            minimal_prompt_estimated_tokens,
            MINIMAL_PLANNING_PROMPT_TOKEN_DIAGNOSTIC_THRESHOLD,
            ultra_dense_planning_context,
        )
        emit_live(
            "WARN",
            f"{retry_message} (timeout: {minimal_timeout}s)",
            metadata={
                "phase": "planning",
                "retry": "minimal_prompt_first" if minimal_first else "minimal_prompt",
                "reason": reason[:240],
                "timeout_seconds": minimal_timeout,
                "planner_grounding": planner_grounding_evidence(
                    planner_contract,
                    runtime_context={
                        "planning_attempt": "minimal",
                        "project_dir": str(project_dir),
                        "workflow_profile": workflow_profile,
                        "validation_profile": validation_profile,
                        "project_context_available": bool(project_context),
                        "workspace_has_existing_files": workspace_has_existing_files,
                    },
                    planner_prompt=minimal_prompt,
                ),
                **minimal_prompt_diagnostics,
            },
        )
        if ultra_dense_planning_context:
            emit_live(
                "WARN",
                "[ORCHESTRATION] Minimal planning prompt is still above the diagnostic token threshold",
                metadata={
                    "phase": "planning",
                    "reason": "ultra_dense_planning_context",
                    "strategy": "minimal_prompt",
                    **minimal_prompt_diagnostics,
                },
            )
        emit_live(
            "INFO",
            (
                "[ORCHESTRATION] Planning attempt 2 is now running with the minimal "
                f"prompt (timeout: {minimal_timeout}s)"
            ),
            metadata={
                "phase": "planning",
                "attempt": 2,
                "strategy": "minimal_prompt",
                "timeout_seconds": minimal_timeout,
                **minimal_prompt_diagnostics,
            },
        )
        planning_attempt_state: Dict[str, Any] = {}
        try:
            return _run_coroutine_from_sync(
                cls._execute_task_with_planning_lock(
                    runtime_service,
                    minimal_prompt,
                    timeout_seconds=minimal_timeout,
                    reuse_task_session=False,
                    diagnostic_label="MINIMAL_PLANNING",
                    diagnostic_metadata={
                        "planning_attempt": "minimal",
                        **minimal_prompt_diagnostics,
                    },
                    direct_planning_state=planning_attempt_state,
                    **cls.planning_generation_kwargs(runtime_service),
                )
            )
        except Exception as exc:
            if not cls._looks_like_timeout_error(exc):
                raise
            if cls._is_no_model_output_planning_timeout(exc):
                diagnostics = cls._get_runtime_diagnostics(exc)
                diagnostics["planning_failure_class"] = "planner_no_model_output"
                emit_live(
                    "ERROR",
                    (
                        "[ORCHESTRATION] Planning backend timed out without model "
                        "output; skipping equivalent ultra-minimal retry"
                    ),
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
            ultra_minimal_timeout = min(
                timeout_seconds, ULTRA_MINIMAL_PLANNING_TIMEOUT_SECONDS
            )
            ultra_minimal_prompt = cls.build_ultra_minimal_planning_prompt(
                task_description,
                project_dir,
                prompt_profile=prompt_profile,
                workflow_profile=workflow_profile,
                workflow_phases=workflow_phases,
                workspace_has_existing_files=workspace_has_existing_files,
                validation_profile=validation_profile,
                project_context=project_context,
                workspace_identity=workspace_identity,
                planner_contract=planner_contract,
                source_materialization=source_materialization,
                read_only_observation=read_only_observation,
                intent_mode=intent_mode,
            )
            ultra_minimal_prompt = cls.include_execution_capability_contract(
                ultra_minimal_prompt,
                runtime_service=runtime_service,
                project_dir=project_dir,
            )
            ultra_minimal_prompt_diagnostics = {
                "planning_prompt_builder": "ultra_minimal_planning_prompt",
                "planning_prompt_profile": prompt_profile,
                "planning_prompt_sha256": hashlib.sha256(
                    ultra_minimal_prompt.encode("utf-8")
                ).hexdigest(),
                "ultra_minimal_prompt_chars": len(ultra_minimal_prompt),
                "prompt_stage": "P2_SELECTED_PROMPT",
            }
            logger.warning(
                "[ORCHESTRATION] Minimal planning prompt timed out; retrying with ultra-minimal prompt"
            )
            emit_live(
                "WARN",
                (
                    "[ORCHESTRATION] Minimal planning timed out; retrying with "
                    f"ultra-minimal prompt (timeout: {ultra_minimal_timeout}s)"
                ),
                metadata={
                    "phase": "planning",
                    "retry": "ultra_minimal_prompt",
                    "reason": str(exc)[:240],
                    "timeout_seconds": ultra_minimal_timeout,
                    **ultra_minimal_prompt_diagnostics,
                    "planner_grounding": planner_grounding_evidence(
                        planner_contract,
                        runtime_context={
                            "planning_attempt": "ultra_minimal",
                            "project_dir": str(project_dir),
                            "workflow_profile": workflow_profile,
                            "validation_profile": validation_profile,
                            "project_context_available": bool(project_context),
                            "workspace_has_existing_files": workspace_has_existing_files,
                        },
                        planner_prompt=ultra_minimal_prompt,
                    ),
                },
            )
            emit_live(
                "INFO",
                (
                    "[ORCHESTRATION] Planning attempt 3 is now running with the "
                    f"ultra-minimal prompt (timeout: {ultra_minimal_timeout}s)"
                ),
                metadata={
                    "phase": "planning",
                    "attempt": 3,
                    "strategy": "ultra_minimal_prompt",
                    "timeout_seconds": ultra_minimal_timeout,
                    **ultra_minimal_prompt_diagnostics,
                    "planner_grounding": planner_grounding_evidence(
                        planner_contract,
                        runtime_context={
                            "planning_attempt": "ultra_minimal",
                            "project_dir": str(project_dir),
                            "workflow_profile": workflow_profile,
                            "validation_profile": validation_profile,
                            "project_context_available": bool(project_context),
                            "workspace_has_existing_files": workspace_has_existing_files,
                        },
                        planner_prompt=ultra_minimal_prompt,
                    ),
                },
            )
            return _run_coroutine_from_sync(
                cls._execute_task_with_planning_lock(
                    runtime_service,
                    ultra_minimal_prompt,
                    timeout_seconds=ultra_minimal_timeout,
                    reuse_task_session=False,
                    diagnostic_label="ULTRA_MINIMAL_PLANNING",
                    diagnostic_metadata={
                        "planning_attempt": "ultra_minimal",
                        "minimal_prompt_timeout_reason": str(exc)[:240],
                    },
                    direct_planning_state=planning_attempt_state,
                    **cls.planning_generation_kwargs(runtime_service),
                )
            )

    @classmethod
    def repair_output(
        cls,
        runtime_service: Any,
        task_description: str,
        malformed_output: str,
        project_dir: Path,
        timeout_seconds: int,
        logger: logging.Logger,
        emit_live: Any,
        reason: str,
        rejection_reasons: Optional[List[str]] = None,
        prompt_profile: str = "default",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        workspace_has_existing_files: bool = False,
        knowledge_context: Any = None,
        session_id: Optional[int] = None,
        task_id: Optional[int] = None,
        lock_wait_seconds: Optional[float] = None,
        _no_output_retry_used: bool = False,
        _repair_attempt_number: int = 1,
        _compact_no_output_retry: bool = False,
        repair_evidence_attempt: Optional[int] = None,
        guidance_block: str = "",
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        provider_response_evidence_path: Optional[str] = None,
        provider_response_evidence_correlation_id: Optional[str] = None,
        read_only_observation: Any = None,
        repair_source_evidence_sink: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        repair_build_started_at = time.monotonic()
        logger.warning(
            "[ORCHESTRATION] Planning output was malformed but salvageable; "
            f"attempting repair ({reason})"
        )
        timeout_margin_reason = cls._planning_repair_timeout_margin_reason(reason)
        repair_timeout = cls._effective_planning_repair_timeout_for_reason(
            timeout_seconds, reason
        )
        if source_materialization is not None:
            source_block = source_materialization.to_prompt_block(provider_safe=True)
            if (
                source_block
                and "## CURRENT SOURCE MATERIALIZATION" not in guidance_block
            ):
                guidance_block = "\n\n".join(
                    block for block in (guidance_block, source_block) if block
                )

        # P50-CORE-10: every Planning repair returns a complete Plan, so every
        # one needs the resolved command contract, not only the repairs whose
        # rejection was about a command.
        execution_contract = cls._execution_capability_contract(
            runtime_service=runtime_service, project_dir=project_dir
        )

        def _build_repair_prompt(current_guidance_block: str):
            # The command contract is never left out. On the tight fail-safe
            # floor it is first added beside the uncompacted evidence; if that
            # does not fit, the builder compacts optional text to make room. A
            # prompt that still does not fit is refused by the budget check.
            contract_chars = len(execution_contract) + 2 if execution_contract else 0
            on_floor = _repair_prompt_budget() <= repair_prompts.REPAIR_PROMPT_MAX_CHARS
            for reserved in dict.fromkeys(
                (0, contract_chars) if on_floor else (contract_chars,)
            ):
                with repair_prompts.reserve_repair_prompt_chars(reserved):
                    prompt, metadata = _build_plan_repair_prompt(current_guidance_block)
                if (
                    prompt
                    and not isinstance(metadata.get("repair_prompt_failure"), dict)
                    and len(prompt) + contract_chars <= _repair_prompt_budget()
                ):
                    break
            if prompt:
                prompt = cls.include_execution_capability_contract(
                    prompt, runtime_service=runtime_service, project_dir=project_dir
                )
            return prompt, metadata

        def _build_plan_repair_prompt(current_guidance_block: str):
            if _compact_no_output_retry:
                prompt = cls.build_compact_planning_repair_prompt(
                    malformed_output,
                    rejection_reasons=rejection_reasons,
                    prompt_profile=prompt_profile,
                    guidance_block=current_guidance_block,
                    workspace_identity=workspace_identity,
                    planner_contract=planner_contract,
                    task_description=task_description,
                    project_dir=project_dir,
                    source_materialization=source_materialization,
                )
                return prompt, {
                    "source_api_contract_available": False,
                    "source_api_contract_included": False,
                    "source_api_contract_chars": 0,
                    "source_api_contract_compacted": False,
                    "source_api_contract_omitted_reason": "compact_no_output_retry",
                }
            built = cls.build_planning_repair_prompt_with_metadata(
                task_description,
                malformed_output,
                project_dir,
                rejection_reasons=rejection_reasons,
                prompt_profile=prompt_profile,
                workflow_profile=workflow_profile,
                workflow_phases=workflow_phases,
                workspace_has_existing_files=workspace_has_existing_files,
                knowledge_context=knowledge_context,
                workspace_identity=workspace_identity,
                guidance_block=current_guidance_block,
                planner_contract=planner_contract,
                source_materialization=source_materialization,
            )
            return built.prompt, dict(built.metadata)

        # GR12: the repair continues the Planning attempt whose Plan it repairs,
        # so it keeps that attempt's read-only observation, rendered with the
        # same advisory label (never source or mutation authority).  It is
        # compacted to bounded facts, or dropped, rather than allowed to fail
        # the repair when it would exceed the existing prompt budget.
        observation_block = render_discovery_observation(
            read_only_observation, source_materialization
        )
        observation_omitted_reason = None
        if observation_block and "## READ-ONLY OBSERVATION" not in guidance_block:
            entering_prompt, entering_prompt_metadata = _build_repair_prompt(
                guidance_block
            )
            observed_guidance_block = "\n\n".join(
                block for block in (guidance_block, observation_block) if block
            )
            repair_prompt, repair_prompt_metadata = _build_repair_prompt(
                observed_guidance_block
            )
            observation_survived_build = "## READ-ONLY OBSERVATION" in repair_prompt
            observation_compacted_for_builder = len(repair_prompt) < len(
                entering_prompt
            )
            planner_budget_is_stricter_than_builder = (
                _repair_prompt_budget()
                < repair_prompts.effective_repair_prompt_max_chars()
            )
            if (
                len(repair_prompt) <= _repair_prompt_budget()
                and observation_survived_build
                and not (
                    observation_compacted_for_builder
                    and planner_budget_is_stricter_than_builder
                )
                and not isinstance(
                    repair_prompt_metadata.get("repair_prompt_failure"), dict
                )
            ):
                guidance_block = observed_guidance_block
            else:
                if len(repair_prompt) > _repair_prompt_budget():
                    observation_omitted_reason = "over_budget"
                elif (
                    observation_compacted_for_builder
                    and planner_budget_is_stricter_than_builder
                ):
                    observation_omitted_reason = (
                        "prompt_builder_compacted_entering_prompt"
                    )
                elif not observation_survived_build:
                    observation_omitted_reason = "prompt_builder_omitted"
                else:
                    observation_omitted_reason = "prompt_builder_rejected"
                compact_observation_block = (
                    _compact_repair_observation_block(observation_block)
                    if source_materialization is not None
                    and _repair_prompt_budget()
                    <= repair_prompts.REPAIR_PROMPT_MAX_CHARS
                    else ""
                )
                compact_guidance_block = "\n\n".join(
                    block
                    for block in (guidance_block, compact_observation_block)
                    if block
                )
                if compact_observation_block and (
                    compact_observation_block != observation_block
                ):
                    compact_prompt, compact_prompt_metadata = _build_repair_prompt(
                        compact_guidance_block
                    )
                    compact_projection_failure = compact_prompt_metadata.get(
                        "repair_prompt_failure"
                    )
                    if (
                        len(compact_prompt) <= _repair_prompt_budget()
                        and "## READ-ONLY OBSERVATION" in compact_prompt
                        and not isinstance(compact_projection_failure, dict)
                    ):
                        guidance_block = compact_guidance_block
                        repair_prompt = compact_prompt
                        repair_prompt_metadata = compact_prompt_metadata
                        observation_omitted_reason = None
                        repair_prompt_metadata["read_only_observation_compacted"] = True
                    else:
                        repair_prompt, repair_prompt_metadata = (
                            entering_prompt,
                            entering_prompt_metadata,
                        )
                else:
                    repair_prompt, repair_prompt_metadata = (
                        entering_prompt,
                        entering_prompt_metadata,
                    )
        else:
            repair_prompt, repair_prompt_metadata = _build_repair_prompt(guidance_block)
        repair_prompt_metadata["read_only_observation_included"] = (
            "## READ-ONLY OBSERVATION" in repair_prompt
        )
        if observation_omitted_reason:
            repair_prompt_metadata["read_only_observation_omitted_reason"] = (
                observation_omitted_reason
            )
        repair_prompt_metadata.setdefault("prompt_stage", "P2_SELECTED_PROMPT")
        repair_prompt_metadata["repair_source_evidence"] = _repair_source_evidence(
            repair_prompt,
            entering_materialization=source_materialization,
            builder_metadata=repair_prompt_metadata.get(
                "planner_source_materialization"
            ),
            read_only_observation=read_only_observation,
        )
        repair_projection_failure = repair_prompt_metadata.get("repair_prompt_failure")
        if isinstance(repair_projection_failure, dict):
            emit_live(
                "ERROR",
                "[ORCHESTRATION] Required repair source evidence exceeds prompt bound; skipping repair",
                metadata={
                    "phase": "planning",
                    "reason": "required_repair_source_evidence_exceeds_prompt_bound",
                    "repair_attempts": 0,
                    **repair_projection_failure,
                },
            )
            raise PlanningRepairBudgetExceeded(
                "required_repair_source_evidence_exceeds_prompt_bound"
            )
        validation_error_chars = sum(
            len(str(reason_text or "")[:180])
            for reason_text in (rejection_reasons or [])[:5]
        )
        knowledge_context_chars = len(_render_repair_knowledge_block(knowledge_context))
        compact_malformed_output_chars = len(
            _compact_invalid_output_excerpt(malformed_output)
        )
        repair_prompt_build_seconds = time.monotonic() - repair_build_started_at
        includes_project_context = str(project_dir) in repair_prompt or bool(
            re.search(r"\b(project|workspace|baseline)\b", repair_prompt, re.IGNORECASE)
        )
        includes_non_project_context = bool(
            knowledge_context
            or re.search(
                r"\b(knowledge|memory|retrieved)\b", repair_prompt, re.IGNORECASE
            )
        )
        stale_replace_diagnostic_context: Optional[Dict[str, Any]] = None
        if cls._is_stale_replace_repair_reason(reason):
            stale_replace_diagnostic_context = cls._capture_stale_replace_repair_prompt(
                repair_prompt=repair_prompt,
                reason=reason,
                session_id=session_id,
                task_id=task_id,
                repair_attempt_number=_repair_attempt_number,
                repair_prompt_build_seconds=repair_prompt_build_seconds,
                malformed_output_chars=compact_malformed_output_chars,
                validation_error_chars=validation_error_chars,
                knowledge_context_chars=knowledge_context_chars,
                includes_project_context=includes_project_context,
                includes_non_project_context=includes_non_project_context,
            )
            stale_replace_diagnostic_context["stale_replace_repair_diagnostic"] = True
        logger.warning(
            "[ORCHESTRATION] session_id=%s task_id=%s repair_prompt_chars=%s "
            "malformed_output_chars=%s validation_error_chars=%s knowledge_context_chars=%s "
            "includes_project_context=%s includes_non_project_context=%s "
            "source_api_contract_available=%s source_api_contract_included=%s "
            "source_api_contract_chars=%s source_api_contract_compacted=%s "
            "source_api_contract_omitted_reason=%s "
            "repair_reason=%s repair_prompt_build_seconds=%.3f repair_attempts=%s "
            "compact_no_output_retry=%s stale_replace_prompt_hash=%s",
            session_id,
            task_id,
            len(repair_prompt),
            compact_malformed_output_chars,
            validation_error_chars,
            knowledge_context_chars,
            includes_project_context,
            includes_non_project_context,
            repair_prompt_metadata.get("source_api_contract_available"),
            repair_prompt_metadata.get("source_api_contract_included"),
            repair_prompt_metadata.get("source_api_contract_chars"),
            repair_prompt_metadata.get("source_api_contract_compacted"),
            repair_prompt_metadata.get("source_api_contract_omitted_reason"),
            reason[:120],
            repair_prompt_build_seconds,
            _repair_attempt_number,
            _compact_no_output_retry,
            (
                stale_replace_diagnostic_context.get("prompt_sha256_12")
                if stale_replace_diagnostic_context
                else None
            ),
        )
        if len(repair_prompt) > _repair_prompt_budget():
            budget_error = cls._build_repair_prompt_budget_error(
                repair_prompt_chars=len(repair_prompt),
                malformed_output_chars=compact_malformed_output_chars,
                validation_error_chars=validation_error_chars,
                knowledge_context_chars=knowledge_context_chars,
            )
            logger.warning(
                "[ORCHESTRATION] session_id=%s task_id=%s repair_prompt_exceeds_limit "
                "repair_prompt_chars=%s limit=%s",
                session_id,
                task_id,
                len(repair_prompt),
                _repair_prompt_budget(),
            )
            emit_live(
                "ERROR",
                "[ORCHESTRATION] Planning repair prompt exceeded the safe prompt budget; skipping repair",
                metadata={
                    "phase": "planning",
                    "reason": "planning_repair_prompt_too_large",
                    "repair_prompt_chars": len(repair_prompt),
                    "effective_repair_prompt_limit": _repair_prompt_budget(),
                    "malformed_output_chars": compact_malformed_output_chars,
                    "validation_error_chars": validation_error_chars,
                    "knowledge_context_chars": knowledge_context_chars,
                    "repair_prompt_build_seconds": round(
                        repair_prompt_build_seconds, 3
                    ),
                    "repair_attempts": 0,
                    **repair_prompt_metadata,
                    "planner_grounding": planner_grounding_evidence(
                        planner_contract,
                        runtime_context={
                            "planning_attempt": "repair",
                            "repair_attempt": _repair_attempt_number,
                            "session_id": session_id,
                            "task_id": task_id,
                            "project_dir": str(project_dir),
                            "workflow_profile": workflow_profile,
                            "knowledge_context_available": bool(knowledge_context),
                        },
                        planner_prompt=repair_prompt,
                    ),
                },
            )
            raise PlanningRepairBudgetExceeded(budget_error)
        emit_live(
            "WARN",
            (
                "[ORCHESTRATION] Planning output was malformed; attempting one "
                f"repair pass (timeout: {repair_timeout}s)"
            ),
            metadata={
                "phase": "planning",
                "retry": "repair_prompt",
                "reason": reason[:240],
                "timeout_seconds": repair_timeout,
                "stale_replace_timeout_margin": timeout_margin_reason is not None,
                "repair_timeout_margin_reason": timeout_margin_reason,
                "repair_prompt_chars": len(repair_prompt),
                "malformed_output_chars": compact_malformed_output_chars,
                "repair_prompt_build_seconds": round(repair_prompt_build_seconds, 3),
                "repair_attempts": _repair_attempt_number,
                **repair_prompt_metadata,
                "planner_grounding": planner_grounding_evidence(
                    planner_contract,
                    runtime_context={
                        "planning_attempt": "repair",
                        "repair_attempt": _repair_attempt_number,
                        "session_id": session_id,
                        "task_id": task_id,
                        "project_dir": str(project_dir),
                        "workflow_profile": workflow_profile,
                        "knowledge_context_available": bool(knowledge_context),
                    },
                    planner_prompt=repair_prompt,
                ),
            },
        )
        emit_live(
            "INFO",
            (
                "[ORCHESTRATION] Planning repair attempt is now running "
                f"(timeout: {repair_timeout}s)"
            ),
            metadata={
                "phase": "planning",
                "attempt": "repair",
                "strategy": "repair_prompt",
                "compact_no_output_retry": _compact_no_output_retry,
                "timeout_seconds": repair_timeout,
                "stale_replace_timeout_margin": timeout_margin_reason is not None,
                "repair_timeout_margin_reason": timeout_margin_reason,
                "repair_prompt_chars": len(repair_prompt),
                "malformed_output_chars": compact_malformed_output_chars,
                "repair_prompt_build_seconds": round(repair_prompt_build_seconds, 3),
                "repair_attempts": _repair_attempt_number,
                **repair_prompt_metadata,
            },
        )
        repair_started_at = time.monotonic()
        invoke_started_at = repair_started_at
        repair_lock_diagnostics: Dict[str, Any] = {}
        if lock_wait_seconds is not None:
            repair_lock_diagnostics["planning_lock_wait_seconds"] = lock_wait_seconds
        try:
            result = _run_coroutine_from_sync(
                asyncio.wait_for(
                    cls._invoke_repair_prompt(
                        runtime_service,
                        repair_prompt,
                        repair_timeout,
                        lock_diagnostics_out=repair_lock_diagnostics,
                        diagnostic_context=stale_replace_diagnostic_context,
                        response_evidence_path=provider_response_evidence_path,
                        response_evidence_correlation_id=(
                            provider_response_evidence_correlation_id
                        ),
                    ),
                    timeout=repair_timeout,
                )
            )
            repair_duration_seconds = time.monotonic() - repair_started_at
            parser_started_at = time.monotonic()
            runtime_diagnostics = result.get("diagnostics")
            if not isinstance(runtime_diagnostics, dict):
                runtime_diagnostics = {}
            lock_diagnostics = result.get("_planning_lock_diagnostics")
            if isinstance(lock_diagnostics, dict):
                runtime_diagnostics = {**runtime_diagnostics, **lock_diagnostics}
            planning_lock_wait_seconds = result.get(
                "planning_lock_wait_seconds",
                runtime_diagnostics.get("planning_lock_wait_seconds"),
            )
            repair_output_text = str(result.get("output") or "")
            repair_output_chars = len(repair_output_text)
            repair_output_token_estimate = max(0, (repair_output_chars + 3) // 4)
            repair_truncated = "...<truncated" in repair_output_text.lower()
            parser_validation_seconds = time.monotonic() - parser_started_at
            length_limited = cls.response_was_length_limited(result)
            normalized_repair_output_text = (
                None
                if length_limited
                else cls._normalize_repair_json_array_output(repair_output_text)
            )
            if normalized_repair_output_text is None:
                is_fenced = repair_output_text.lstrip().startswith("```")
                contract_reason = (
                    "repair returned markdown-fenced JSON; expected bare JSON array"
                    if is_fenced
                    else "repair returned prose; expected bare JSON array"
                )
                if length_limited:
                    contract_reason = (
                        "repair response reached the provider output limit; "
                        "expected a complete JSON array"
                    )
                cls._record_repair_provider_evidence_contract(
                    provider_response_evidence_path,
                    status="rejected",
                    input_content=repair_output_text,
                    reason=contract_reason,
                    fenced=is_fenced,
                )
                diagnostics = {
                    **runtime_diagnostics,
                    "output_contract_violated": True,
                    "repair_output_fenced": is_fenced,
                    "stdout_chars": repair_output_chars,
                    "stderr_chars": len(str(result.get("stderr") or "")),
                    "repair_attempts": _repair_attempt_number,
                }
                logger.warning(
                    "[ORCHESTRATION] Planning repair output contract violation: %s "
                    "(session_id=%s task_id=%s output_chars=%s repair_attempts=%s)",
                    contract_reason,
                    session_id,
                    task_id,
                    repair_output_chars,
                    _repair_attempt_number,
                )
                emit_live(
                    "ERROR",
                    f"[ORCHESTRATION] Repair output contract violation: {contract_reason}; stopping repair.",
                    metadata={
                        "phase": "planning",
                        "reason": "repair_output_contract_violation",
                        "contract_reason": contract_reason,
                        "repair_output_fenced": is_fenced,
                        "duration_seconds": round(repair_duration_seconds, 3),
                        "repair_prompt_chars": len(repair_prompt),
                        "malformed_output_chars": compact_malformed_output_chars,
                        "repair_reason": reason[:240],
                        "repair_attempts": _repair_attempt_number,
                        "repair_output_chars": repair_output_chars,
                    },
                )
                raise PlanningRepairOutputContractViolation(
                    contract_reason,
                    diagnostics,
                )
            cls._record_repair_provider_evidence_contract(
                provider_response_evidence_path,
                status="accepted",
                input_content=repair_output_text,
                normalized_content=normalized_repair_output_text,
                fenced=repair_output_text.lstrip().startswith("```"),
            )
            if normalized_repair_output_text != repair_output_text:
                result["output"] = normalized_repair_output_text
                emit_live(
                    "WARN",
                    "[ORCHESTRATION] Planning repair returned fenced JSON; normalized to a bare JSON array.",
                    metadata={
                        "phase": "planning",
                        "reason": "planning_repair_fenced_json_normalized",
                        "repair_attempts": _repair_attempt_number,
                        "repair_output_chars": repair_output_chars,
                        "normalized_output_chars": len(normalized_repair_output_text),
                    },
                )
            if repair_duration_seconds > repair_timeout:
                raise TimeoutError(
                    f"Planning repair timed out after {repair_timeout:g}s "
                    f"(duration={repair_duration_seconds:.2f}s)"
                )
            logger.info(
                "[ORCHESTRATION] Planning repair completed in %.2fs "
                "(timeout=%ss session_id=%s task_id=%s output_chars=%s "
                "output_token_estimate=%s truncated=%s parser_validation_seconds=%.3f)",
                repair_duration_seconds,
                repair_timeout,
                session_id,
                task_id,
                repair_output_chars,
                repair_output_token_estimate,
                repair_truncated,
                parser_validation_seconds,
            )
            emit_live(
                "INFO",
                (
                    "[ORCHESTRATION] Planning repair completed "
                    f"in {repair_duration_seconds:.2f}s"
                ),
                metadata={
                    "phase": "planning",
                    "attempt": "repair",
                    "strategy": "repair_prompt",
                    "timeout_seconds": repair_timeout,
                    "duration_seconds": round(repair_duration_seconds, 3),
                    "openclaw_request_seconds": round(
                        repair_duration_seconds - parser_validation_seconds,
                        3,
                    ),
                    "repair_prompt_build_seconds": round(
                        repair_prompt_build_seconds, 3
                    ),
                    "parser_validation_seconds": round(parser_validation_seconds, 3),
                    "repair_output_chars": repair_output_chars,
                    "repair_output_token_estimate": repair_output_token_estimate,
                    "repair_output_truncated": repair_truncated,
                    "repair_attempts": _repair_attempt_number,
                    "planning_lock_wait_seconds": planning_lock_wait_seconds,
                    "repair_backend": result.get("backend"),
                    "planning_repair_direct": runtime_diagnostics.get(
                        "planning_repair_direct"
                    )
                    is True,
                    "direct_repair_seconds": (
                        runtime_diagnostics.get("duration_seconds")
                        if runtime_diagnostics.get("planning_repair_direct") is True
                        else None
                    ),
                    "direct_repair_timeout_seconds": (
                        runtime_diagnostics.get("timeout_seconds")
                        if runtime_diagnostics.get("planning_repair_direct") is True
                        else None
                    ),
                    "openclaw_process_seconds": runtime_diagnostics.get(
                        "duration_seconds"
                    ),
                    "openclaw_first_output_after_seconds": runtime_diagnostics.get(
                        "first_output_after_seconds"
                    ),
                },
            )
            record_pending_planning_repair_triplet(
                project_dir=project_dir,
                session_id=session_id,
                task_id=task_id,
                # PER1: the evidence join uses the one identity the repair
                # dispatcher minted for this generation, not the Planner-local
                # no-output retry counter, so the arbitration writer that
                # persists this triplet looks it up under the same key.
                evidence_seq=(
                    repair_evidence_attempt
                    if repair_evidence_attempt is not None
                    else _repair_attempt_number
                ),
                previous_plan_text=malformed_output,
                repair_prompt=repair_prompt,
                repaired_plan_text=str(result.get("output") or ""),
                metadata={
                    "repair_reason": reason[:240],
                    "repair_backend": result.get("backend"),
                    "repair_prompt_chars": len(repair_prompt),
                    "malformed_output_chars": compact_malformed_output_chars,
                    "repair_output_chars": repair_output_chars,
                    "normalized_output_chars": len(str(result.get("output") or "")),
                    "repair_duration_seconds": round(repair_duration_seconds, 3),
                    "repair_attempts": _repair_attempt_number,
                    "compact_no_output_retry": _compact_no_output_retry,
                    **repair_prompt_metadata,
                },
            )
            result.pop("_planning_lock_diagnostics", None)
            if repair_source_evidence_sink is not None:
                # P50-CORE-15: the funnel judges the repaired Plan by this record.
                repair_source_evidence_sink["evidence"] = repair_prompt_metadata.get(
                    "repair_source_evidence"
                )
            return result
        except PlanningRepairOutputContractViolation:
            raise
        except PlanningRepairNoOutputTimeout:
            raise
        except Exception as exc:
            repair_duration_seconds = time.monotonic() - repair_started_at
            openclaw_request_seconds = time.monotonic() - invoke_started_at
            if cls._is_no_output_repair_timeout(exc):
                diagnostics = cls._get_runtime_diagnostics(exc)
                if not _no_output_retry_used:
                    logger.warning(
                        "[ORCHESTRATION] Planning repair produced no output before %.2fs; "
                        "retrying repair once "
                        "(repair_prompt_chars=%s malformed_output_chars=%s reason=%s)",
                        repair_duration_seconds,
                        len(repair_prompt),
                        compact_malformed_output_chars,
                        reason[:120],
                    )
                    emit_live(
                        "WARN",
                        "[ORCHESTRATION] Planning repair produced no output; retrying once.",
                        metadata={
                            "phase": "planning",
                            "reason": "planning_repair_no_output_retry",
                            "timeout_seconds": PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS,
                            "duration_seconds": round(repair_duration_seconds, 3),
                            "repair_prompt_chars": len(repair_prompt),
                            "malformed_output_chars": compact_malformed_output_chars,
                            "repair_reason": reason[:240],
                            "repair_attempts": _repair_attempt_number,
                            "next_repair_attempt": _repair_attempt_number + 1,
                            "next_strategy": "compact_repair_prompt",
                            "timeout_boundary": diagnostics.get("timeout_boundary")
                            or "repair_no_output",
                            "planning_lock_wait_seconds": diagnostics.get(
                                "planning_lock_wait_seconds"
                            ),
                            "openclaw_process_seconds": diagnostics.get(
                                "duration_seconds"
                            ),
                            "process_pid": diagnostics.get("process_pid"),
                        },
                    )
                    return cls.repair_output(
                        runtime_service=runtime_service,
                        task_description=task_description,
                        malformed_output=malformed_output,
                        project_dir=project_dir,
                        timeout_seconds=timeout_seconds,
                        logger=logger,
                        emit_live=emit_live,
                        reason=reason,
                        rejection_reasons=rejection_reasons,
                        prompt_profile=prompt_profile,
                        workflow_profile=workflow_profile,
                        workflow_phases=workflow_phases,
                        workspace_has_existing_files=workspace_has_existing_files,
                        knowledge_context=knowledge_context,
                        session_id=session_id,
                        task_id=task_id,
                        lock_wait_seconds=lock_wait_seconds,
                        _no_output_retry_used=True,
                        _repair_attempt_number=_repair_attempt_number + 1,
                        repair_evidence_attempt=repair_evidence_attempt,
                        _compact_no_output_retry=True,
                        guidance_block=guidance_block,
                        workspace_identity=workspace_identity,
                        planner_contract=planner_contract,
                        # Prompt-neutral: guidance_block already carries this
                        # block; passed so retry evidence can describe it.
                        source_materialization=source_materialization,
                        provider_response_evidence_path=provider_response_evidence_path,
                        provider_response_evidence_correlation_id=(
                            provider_response_evidence_correlation_id
                        ),
                        repair_source_evidence_sink=repair_source_evidence_sink,
                    )
                timeout_exc = PlanningRepairNoOutputTimeout(
                    (
                        "Planning repair produced no output before "
                        f"{PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS:g}s "
                        f"(duration={repair_duration_seconds:.2f}s)"
                    ),
                    diagnostics,
                )
                logger.warning(
                    "[ORCHESTRATION] Planning repair produced no output before %.2fs; "
                    "stopping after one retry "
                    "(first_output_after=%s stdout_chars=%s stderr_chars=%s "
                    "return_code=%s cancelled=%s timeout_boundary=%s "
                    "repair_prompt_chars=%s malformed_output_chars=%s reason=%s "
                    "repair_attempts=%s)",
                    repair_duration_seconds,
                    diagnostics.get("first_output_after_seconds"),
                    diagnostics.get("stdout_chars", 0),
                    diagnostics.get("stderr_chars", 0),
                    diagnostics.get("return_code"),
                    diagnostics.get("cancelled"),
                    diagnostics.get("timeout_boundary") or "repair_no_output",
                    len(repair_prompt),
                    compact_malformed_output_chars,
                    reason[:120],
                    _repair_attempt_number,
                )
                emit_live(
                    "ERROR",
                    (
                        "[ORCHESTRATION] Repair prompt was built, but OpenClaw "
                        "produced no output before timeout."
                    ),
                    metadata={
                        "phase": "planning",
                        "reason": "planning_repair_no_output_timeout",
                        "timeout_seconds": PLANNING_REPAIR_NO_OUTPUT_TIMEOUT_SECONDS,
                        "duration_seconds": round(repair_duration_seconds, 3),
                        "repair_prompt_build_seconds": round(
                            repair_prompt_build_seconds, 3
                        ),
                        "openclaw_request_seconds": round(openclaw_request_seconds, 3),
                        "repair_prompt_chars": len(repair_prompt),
                        "malformed_output_chars": compact_malformed_output_chars,
                        "repair_reason": reason[:240],
                        "repair_attempts": _repair_attempt_number,
                        "first_output_delay": diagnostics.get(
                            "first_output_after_seconds"
                        ),
                        "stdout_chars": diagnostics.get("stdout_chars", 0),
                        "stderr_chars": diagnostics.get("stderr_chars", 0),
                        "return_code": diagnostics.get("return_code"),
                        "cancelled": diagnostics.get("cancelled"),
                        "timeout_boundary": diagnostics.get("timeout_boundary")
                        or "repair_no_output",
                        "parser_validation_seconds": None,
                        "planning_lock_wait_seconds": diagnostics.get(
                            "planning_lock_wait_seconds"
                        ),
                        "openclaw_process_seconds": diagnostics.get("duration_seconds"),
                        "openclaw_no_output_elapsed_seconds": diagnostics.get(
                            "no_output_timeout_elapsed_seconds"
                        ),
                        "process_pid": diagnostics.get("process_pid"),
                    },
                )
                raise timeout_exc from exc
            provider_failure_classification = getattr(
                exc, "provider_failure_classification", None
            )
            initial_diagnostics = cls._get_runtime_diagnostics(exc)
            provider_failure_classification = (
                provider_failure_classification
                or initial_diagnostics.get("provider_failure_classification")
            )
            if (
                isinstance(exc, (TimeoutError, asyncio.TimeoutError))
                or provider_failure_classification == "provider_timeout"
            ):
                diagnostics = cls._get_runtime_diagnostics(exc)
                if diagnostics:
                    repair_lock_diagnostics.update(diagnostics)
                timeout_owner = (
                    "provider_timeout"
                    if provider_failure_classification == "provider_timeout"
                    else "planner_wait_for"
                )
                inner_timeout_boundary = diagnostics.get("timeout_boundary")
                diagnostics = {
                    **cls._repair_invocation_diagnostics(
                        runtime_service, repair_prompt, repair_timeout
                    ),
                    **diagnostics,
                    "timeout_owner": timeout_owner,
                    "inner_timeout_boundary": inner_timeout_boundary,
                    "timeout_boundary": (
                        inner_timeout_boundary
                        if timeout_owner == "provider_timeout"
                        else "planner_wait_for"
                    ),
                    "provider_failure_classification": provider_failure_classification,
                    "failure_category": (
                        provider_failure_classification or "planning_repair_timeout"
                    ),
                    "late_response_discarded": timeout_owner == "planner_wait_for",
                    "duration_seconds": round(repair_duration_seconds, 3),
                    "openclaw_request_seconds": round(openclaw_request_seconds, 3),
                }
                timeout_exc = PlanningRepairTimeout(
                    f"Planning repair timed out after {repair_timeout:g}s "
                    f"(owner={timeout_owner} duration={repair_duration_seconds:.2f}s)",
                    diagnostics,
                )
                logger.warning(
                    "[ORCHESTRATION] Planning repair prompt timed out after %.2fs; "
                    "stopping instead of retrying repair "
                    "(repair_prompt_chars=%s malformed_output_chars=%s reason=%s "
                    "repair_prompt_build_seconds=%.3f openclaw_request_seconds=%.3f "
                    "repair_attempts=1 timeout_seconds=%s timeout_owner=%s "
                    "provider=%s model=%s endpoint=%s late_response_discarded=%s)",
                    repair_duration_seconds,
                    len(repair_prompt),
                    compact_malformed_output_chars,
                    reason[:120],
                    repair_prompt_build_seconds,
                    openclaw_request_seconds,
                    repair_timeout,
                    timeout_owner,
                    diagnostics.get("provider_backend"),
                    diagnostics.get("provider_model"),
                    diagnostics.get("provider_endpoint"),
                    diagnostics.get("late_response_discarded"),
                )
                emit_live(
                    "ERROR",
                    "[ORCHESTRATION] Planning repair diagnostics captured timeout boundary",
                    metadata={
                        "phase": "planning",
                        "reason": "malformed_planning_output_repair_timeout",
                        "timeout_seconds": repair_timeout,
                        "duration_seconds": round(repair_duration_seconds, 3),
                        "repair_prompt_build_seconds": round(
                            repair_prompt_build_seconds, 3
                        ),
                        "openclaw_request_seconds": round(openclaw_request_seconds, 3),
                        "repair_prompt_chars": len(repair_prompt),
                        "malformed_output_chars": compact_malformed_output_chars,
                        "repair_reason": reason[:240],
                        "repair_attempts": _repair_attempt_number,
                        "timeout_owner": timeout_owner,
                        "timeout_boundary": diagnostics.get("timeout_boundary"),
                        "provider_failure_classification": provider_failure_classification,
                        "failure_category": diagnostics.get("failure_category"),
                        "provider_backend": diagnostics.get("provider_backend"),
                        "provider_model": diagnostics.get("provider_model"),
                        "provider_endpoint": diagnostics.get("provider_endpoint"),
                        "late_response_discarded": diagnostics.get(
                            "late_response_discarded"
                        ),
                        "repair_prompt_estimated_tokens": diagnostics.get(
                            "repair_prompt_estimated_tokens"
                        ),
                        "repair_context_estimated_tokens": diagnostics.get(
                            "repair_context_estimated_tokens"
                        ),
                        "provider_context_window_tokens": diagnostics.get(
                            "provider_context_window_tokens"
                        ),
                        "planning_lock_wait_seconds": repair_lock_diagnostics.get(
                            "planning_lock_wait_seconds"
                        ),
                    },
                )
                raise timeout_exc from exc
            if cls._looks_like_timeout_error(exc):
                logger.warning(
                    "[ORCHESTRATION] Planning repair prompt timed out after %.2fs; "
                    "stopping instead of retrying repair "
                    "(repair_prompt_chars=%s malformed_output_chars=%s reason=%s "
                    "repair_prompt_build_seconds=%.3f openclaw_request_seconds=%.3f "
                    "repair_attempts=1 timeout_seconds=%s)",
                    repair_duration_seconds,
                    len(repair_prompt),
                    compact_malformed_output_chars,
                    reason[:120],
                    repair_prompt_build_seconds,
                    openclaw_request_seconds,
                    repair_timeout,
                )
            else:
                logger.warning(
                    "[ORCHESTRATION] Planning repair failed after %.2fs "
                    "(timeout=%ss session_id=%s task_id=%s "
                    "repair_prompt_build_seconds=%.3f openclaw_request_seconds=%.3f "
                    "repair_attempts=1): %s",
                    repair_duration_seconds,
                    repair_timeout,
                    session_id,
                    task_id,
                    repair_prompt_build_seconds,
                    openclaw_request_seconds,
                    exc,
                )
            raise
