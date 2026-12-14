"""OpenClaw Session Service

Integration service for orchestrating AI development tasks via OpenClaw sessions.
Handles session lifecycle, tool execution tracking, and log streaming.
Implements multi-step orchestration workflow: PLANNING → EXECUTING → DEBUGGING → DONE

OPTIMIZATIONS:
- Reduced planning time through context caching and prompt optimization
- Reduced execution time by minimizing logging overhead
- Added streaming for better user experience
- Implemented request compression
- Enhanced error handling with intelligent recovery

"""

import json
import subprocess
import logging
import asyncio
import contextlib
import hashlib
import os
import shutil
import shlex
import time
import re
import tempfile
import uuid
from types import SimpleNamespace
from typing import Optional, Dict, Any, List, Callable
from datetime import UTC, datetime
from pathlib import Path
from sqlalchemy.orm import Session
from app.models import Session as SessionModel, Task, LogEntry, Project
from app.config import settings
from app.services.agents.agent_backends import BackendDescriptor, get_backend_descriptor
from app.services.agents.interfaces import (
    AgentInterfaceDescriptor,
    AgentRuntimeError,
    ContextWindowPolicy,
    RuntimeBackendResult,
    RetryStrategy,
    UnsupportedCapabilityError,
)
from app.services.agents.runtime_adapters.openclaw_adapter import (
    has_verified_openclaw_provider_result,
    normalize_openclaw_execution_result,
    parse_openclaw_provider_result,
)
from app.services.agents.runtime_configuration import RuntimeConfiguration
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.model_adaptation import (
    get_adaptation_profile,
    resolve_adaptation_profile,
)
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.services.agents.subprocess_lifecycle import (
    register_process_group,
    unregister_process_group,
    kill_process_group,
)
from app.services.orchestration.task_rules import (
    should_execute_in_canonical_project_root,
)
from app.services.orchestration.validation.git_containment_guard import (
    build_git_containment_env,
    cleanup_git_containment_shim,
)
from app.services.orchestration.execution.executor_workspace_binding import (
    ExecutorWorkspaceBinding,
    ExecutorWorkspaceBindingError,
    bind_openclaw_workspace,
    create_managed_binding,
    project_local_openclaw_config,
    restricted_openclaw_environment,
    write_projected_local_auth_profile,
)
from app.services.orchestration.validation.runtime_pollution_guard import (
    detect_runtime_pollution,
    existing_known_scaffold_entries,
    snapshot_workspace_entry_evidence,
    snapshot_top_level_entries,
)
from app.services.orchestration.validation.workspace_guard import (
    has_recent_file_activity,
)
from app.runtime_naming import (
    BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL,
    canonical_diagnostic_label,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.observability import (
    build_text_trace_payload,
    start_langfuse_observation,
    update_langfuse_observation,
)
from app.services.observability.openclaw_diagnostics import (
    OpenClawDiagnosticEvent,
    build_openclaw_diagnostic_metadata,
    event_for_diagnostic_label,
    event_for_invocation_kind,
    normalize_openclaw_diagnostic_metadata,
    openclaw_diagnostic_message,
)
from app.services.observability.planning_provider_evidence import (
    begin_planning_provider_evidence_from_runtime,
)
from app.services.permissions.approval import PermissionApprovalService
from app.services.orchestration.prompt_optimization import (
    optimize_prompt,
    perf_tracker,
)
from app.services.workspace.checkpoint_service import CheckpointService, CheckpointError
from app.services.tasks.tool_tracking import ToolTrackingService
from app.services.workspace.system_settings import (
    get_effective_agent_backend,
    get_effective_agent_model_family,
    get_effective_runtime_root,
)
from app.services.workspace.workspace_paths import (
    HYDRATION_EXCLUDED_NAMES,
    copy_project_tree,
    is_executor_runtime_scaffold,
)
from app.services.agents.openclaw_response import (
    channel_metadata as _openclaw_channel_metadata,
    looks_like_openclaw_diagnostic_payload as _looks_like_openclaw_diagnostic_payload,
    parse_openclaw_response as _parse_openclaw_cli_response,
    payload_contains_model_content as _payload_contains_model_content,
    partial_model_content_seen as _partial_model_content_seen,
    recover_json_like_output_from_stderr as _recover_json_like_output_from_stderr,
    stream_diagnostics_summary as _stream_diagnostics_summary,
    summarize_cli_error as _summarize_cli_error,
    text_contains_model_content as _text_contains_model_content,
)

logger = logging.getLogger(__name__)

OPENCLAW_CLI_LOCK_RETRY_ATTEMPTS = int(
    os.environ.get("ORCHESTRATOR_OPENCLAW_CLI_LOCK_RETRY_ATTEMPTS", "4")
)
OPENCLAW_CLI_LOCK_RETRY_BASE_SECONDS = float(
    os.environ.get("ORCHESTRATOR_OPENCLAW_CLI_LOCK_RETRY_BASE_SECONDS", "0.75")
)
OPENCLAW_CLI_LOCK_MARKERS = (
    "session file locked",
    "sessions.json.lock",
)
STRICT_PROVIDER_SESSION_PREFIXES = frozenset({"planning-brief", "structured-task-plan"})
PINNED_OPENCLAW_VERSION = "2026.4.10"
STRICT_PROVIDER_MAX_OUTPUT_TOKENS = 16_384

# Phase 22C-0: process-lifetime cache for `openclaw --version` diagnostics
# (see OpenClawSessionService._resolve_openclaw_cli_version).
_OPENCLAW_VERSION_CACHE: Dict[tuple, Optional[str]] = {}

_NOISY_OPENCLAW_STDERR_PATTERNS = (
    re.compile(r"^[\[\]{}],?$"),
    re.compile(r'^"payloads":\s*\[$'),
    re.compile(r'^"text":\s*".*",?$'),
    re.compile(r'^"mediaUrl":\s*(null|".*"),?$'),
    re.compile(r'^"meta":\s*{$'),
    re.compile(r'^"durationMs":\s*\d+,?$'),
    re.compile(r'^"agentMeta":\s*{$'),
    re.compile(r'^"sessionId":\s*"[^"]+",?$'),
    re.compile(r'^"sessionKey":\s*"[^"]+",?$'),
    re.compile(r'^"provider":\s*"[^"]+",?$'),
    re.compile(r'^"model":\s*"[^"]+",?$'),
    re.compile(r'^"lastCallUsage":\s*{$'),
    re.compile(r'^"input":\s*\d+,?$'),
    re.compile(r'^"output":\s*\d+,?$'),
    re.compile(r'^"cacheRead":\s*\d+,?$'),
    re.compile(r'^"cacheWrite":\s*\d+,?$'),
    re.compile(r'^"listChars":\s*\d+,?$'),
    re.compile(r'^"tools":\s*{$'),
    re.compile(r'^"propertiesCount":\s*\d+,?$'),
    re.compile(r'^"schemaChars":\s*\d+,?$'),
    re.compile(r'^"summaryChars":\s*\d+,?$'),
    re.compile(r'^"promptChars":\s*\d+,?$'),
    re.compile(r'^"blockChars":\s*\d+,?$'),
    re.compile(r'^"rawChars":\s*\d+,?$'),
    re.compile(r'^"injectedChars":\s*\d+,?$'),
    re.compile(r'^"truncated":\s*(true|false),?$'),
    re.compile(r'^"missing":\s*(true|false),?$'),
    re.compile(r'^"replayInvalid":\s*(true|false),?$'),
    re.compile(r'^"livenessState":\s*"[^"]+",?$'),
    re.compile(r'^"stopReason":\s*"[^"]+",?$'),
    re.compile(r'^"path":\s*".*",?$'),
    re.compile(r'^"name":\s*"[^"]+",?$'),
    re.compile(r'^"entries":\s*\[$'),
    re.compile(r'^"skills":\s*{$'),
    re.compile(
        r"^(?:\x1b\[[0-9;]*m)*\[agents\](?:\x1b\[[0-9;]*m)*\s+"
        r"(?:\x1b\[[0-9;]*m)*synced openai-codex credentials from external cli"
        r"(?:\x1b\[[0-9;]*m)*$"
    ),
)


class OpenClawSessionError(AgentRuntimeError):
    """Custom exception for OpenClaw session errors"""

    runtime_diagnostics: Dict[str, Any] | None = None


class _CapturedStreamDigest:
    """Track exact subprocess bytes without retaining their contents."""

    def __init__(self) -> None:
        self.byte_length = 0
        self._digest = hashlib.sha256()

    def update(self, chunk: bytes) -> None:
        self.byte_length += len(chunk)
        self._digest.update(chunk)

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()


def _captured_evaluator_stream_metadata(
    captures: Optional[Dict[str, _CapturedStreamDigest]],
) -> Dict[str, Any]:
    if captures is None:
        return {}
    return {
        "stdout_byte_length": captures["stdout"].byte_length,
        "stderr_byte_length": captures["stderr"].byte_length,
        "stdout_sha256": captures["stdout"].sha256,
        "stderr_sha256": captures["stderr"].sha256,
    }


def _capture_evaluator_stream_chunk(
    captures: Optional[Dict[str, _CapturedStreamDigest]],
    stream_name: str,
    chunk: bytes,
) -> None:
    if captures is not None:
        captures[stream_name].update(chunk)


class OpenClawNoOutputTimeoutError(OpenClawSessionError):
    """Raised when a one-shot OpenClaw prompt produces no output before its guard."""

    def __init__(self, message: str, diagnostics: Dict[str, Any]):
        super().__init__(message)
        self.runtime_diagnostics = diagnostics
        self.provider_failure_classification = "provider_timeout"


class OpenClawAgentSelectionError(OpenClawSessionError):
    """Raised when no configured OpenClaw agent matches the resolved project
    workspace and Orchestrator refuses to fall back to OpenClaw's default
    agent/workspace (Phase 22C-0 fail-closed containment)."""

    failure_category = "runtime_workspace_binding_mismatch"


class OpenClawWorkspaceBindingError(OpenClawSessionError):
    """Raised before dispatch when a sandbox binding cannot be proven."""

    failure_category = "runtime_workspace_binding_mismatch"


class OpenClawProviderControlError(OpenClawSessionError):
    """Raised when strict Protocol v2 controls cannot be proven/applied."""


class OpenClawSessionService:
    """Service for managing OpenClaw session orchestration"""

    _stream_diagnostics_summary = staticmethod(_stream_diagnostics_summary)
    _looks_like_openclaw_diagnostic_payload = staticmethod(
        _looks_like_openclaw_diagnostic_payload
    )
    _payload_contains_model_content = staticmethod(_payload_contains_model_content)
    _text_contains_model_content = staticmethod(_text_contains_model_content)
    _channel_metadata = staticmethod(_openclaw_channel_metadata)
    _recover_json_like_output_from_stderr = staticmethod(
        _recover_json_like_output_from_stderr
    )
    _partial_model_content_seen = staticmethod(_partial_model_content_seen)
    _summarize_cli_error = staticmethod(_summarize_cli_error)

    @staticmethod
    def _classify_activity(
        *,
        timed_out: bool,
        cancelled: bool,
        timeout_boundary: Optional[str],
        no_output_timeout: bool,
        output_started: bool,
        response_ready: bool,
        partial_response_seen: bool,
        return_code: Optional[int],
    ) -> str:
        """Return the one canonical terminal classification for an invocation."""

        if timeout_boundary == "caller_cancelled" or (cancelled and not timed_out):
            return "caller_cancelled"
        if timed_out:
            if no_output_timeout or not output_started:
                return "no_output_timeout"
            if partial_response_seen:
                return "partial_stream_stall"
            return "provider_process_timeout"
        if response_ready:
            return "completed"
        if return_code not in {None, 0}:
            return "provider_process_failure"
        return "missing_result"

    @staticmethod
    def _activity_state_for_classification(
        classification: str, *, output_started: bool
    ) -> str:
        if classification == "completed":
            return "terminal_response"
        if classification == "partial_stream_stall":
            return "stream_stalled"
        if classification == "caller_cancelled":
            return "caller_cancelled"
        if classification == "no_output_timeout":
            return "startup_wait"
        return "active_output" if output_started else "startup_wait"

    @staticmethod
    async def _terminate_process_with_bounded_reap(
        process: asyncio.subprocess.Process,
        diagnostics: Dict[str, Any],
    ) -> None:
        """Terminate a provider process group and reap its child boundedly."""

        cleanup_started_at = time.monotonic()
        kill_process_group(process.pid)
        cleanup_timed_out = False
        cleanup_reap_attempts = 1
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            cleanup_timed_out = True
            cleanup_reap_attempts = 2
            with contextlib.suppress(ProcessLookupError):
                getattr(process, "kill")()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5)
        diagnostics.update(
            {
                "cleanup_seconds": round(time.monotonic() - cleanup_started_at, 3),
                "cleanup_timed_out": cleanup_timed_out,
                "cleanup_reap_attempts": cleanup_reap_attempts,
                "cleanup_status": (
                    "completed" if process.returncode is not None else "timed_out"
                ),
            }
        )

    def _parse_openclaw_response(
        self,
        result: Any,
        *,
        expected_session_id: str | None = None,
        strict_provider_result: bool = False,
        capture_response_diagnostics: bool = False,
    ) -> Dict[str, Any]:
        if strict_provider_result:
            return parse_openclaw_provider_result(
                result,
                expected_session_id=expected_session_id,
            )

        parser_diagnostics = {
            "[OPENCLAW_PARSER][CLI_NONZERO_EXIT]": (
                "provider_failure",
                "failed",
                "cli_nonzero_exit",
            ),
            "[OPENCLAW_PARSER][CONTEXT_LIMIT]": (
                "provider_failure",
                "failed",
                "runtime_error",
            ),
            "[OPENCLAW_PARSER][STDERR_RESPONSE_RECOVERED]": (
                "response_parse_failure",
                "parsed",
                None,
            ),
            "[OPENCLAW_PARSER][EMPTY_RESPONSE]": (
                "response_parse_failure",
                "response_missing",
                "response_parse_failure",
            ),
            "[OPENCLAW_PARSER][PROVENANCE_MISMATCH]": (
                "response_parse_failure",
                "invalid_envelope",
                "response_parse_failure",
            ),
            "[OPENCLAW_PARSER][ABORTED_RESPONSE]": (
                "provider_failure",
                "failed",
                "runtime_error",
            ),
            "[OPENCLAW_PARSER][GARBLED_OUTPUT]": (
                "response_parse_failure",
                "invalid_json",
                "response_parse_failure",
            ),
            "Failed to parse JSON, using raw output": (
                "response_parse_failure",
                "invalid_json",
                None,
            ),
            "[OPENCLAW_PARSER][CONTEXT_EXCEPTION]": (
                "provider_failure",
                "failed",
                "runtime_error",
            ),
            "[OPENCLAW_PARSER][PROCESS_TERMINATED]": (
                "provider_failure",
                "failed",
                "interrupted",
            ),
            "[OPENCLAW_PARSER][PARSER_EXCEPTION]": (
                "response_parse_failure",
                "failed",
                "response_parse_failure",
            ),
        }

        def log_parser_diagnostic(level: str, _message: str, **_kwargs: Any) -> None:
            category, outcome, failure = parser_diagnostics.get(
                _message,
                ("response_parse_failure", "failed", "response_parse_failure"),
            )
            diagnostic_data: Dict[str, Any] = {
                "diagnostic_category": category,
                "parser_outcome": outcome,
            }
            if _message == "[OPENCLAW_PARSER][STDERR_RESPONSE_RECOVERED]":
                diagnostic_data["selected_response_channel"] = "stderr"
                diagnostic_data["response_present"] = True
            if isinstance(result, subprocess.CompletedProcess):
                diagnostic_data["return_code"] = result.returncode
            safe_level = level if level in {"INFO", "WARN", "ERROR"} else "INFO"
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.RESPONSE_PARSER,
                diagnostic_data,
                level=safe_level,
                failure_category=failure,
            )

        return _parse_openclaw_cli_response(
            result,
            log_parser_diagnostic,
            expected_session_id=expected_session_id,
            capture_diagnostics=capture_response_diagnostics,
        )

    MAX_PROMPT_LENGTH = 50000  # Leave room for model overhead
    STREAM_READ_LIMIT = 262144  # Allow large JSON/log lines from newer OpenClaw builds

    @staticmethod
    def _is_openclaw_cli_lock_contention(stdout_text: str, stderr_text: str) -> bool:
        combined = f"{stdout_text}\n{stderr_text}".lower()
        return any(marker in combined for marker in OPENCLAW_CLI_LOCK_MARKERS)

    def __init__(
        self,
        db: Session,
        session_id: int,
        task_id: Optional[int] = None,
        use_demo_mode: Optional[bool] = None,
        task_execution_id: Optional[int] = None,
        runtime_configuration: RuntimeConfiguration | None = None,
    ):
        self.db = db
        self.session_id = session_id
        self.task_id = task_id
        # Use config value if not explicitly provided
        self.use_demo_mode = (
            use_demo_mode if use_demo_mode is not None else settings.DEMO_MODE
        )
        self.session_model = (
            db.query(SessionModel).filter(SessionModel.id == session_id).first()
        )
        self.task_model = (
            db.query(Task).filter(Task.id == task_id).first() if task_id else None
        )
        self.task_execution_id = task_execution_id
        self.project_id: Optional[int] = None
        # Phase 23C: explicit single-source-of-truth override for the
        # execution cwd, set by dispatch when RUNTIME_WORKSPACE_ENABLED
        # redirects execution into a Task Execution Sandbox. When set,
        # _resolve_execution_cwd() returns it directly instead of
        # re-deriving the project/task workspace path independently.
        self.execution_cwd_override: Optional[str] = None
        # Phase 23D: set only by bind_runtime_workspace(), when a Runtime
        # Executor Context is sandboxed. Overrides where this instance
        # resolves openclaw.json from (an ephemeral, per-invocation copy),
        # never the operator's real ~/.openclaw/openclaw.json.
        self._openclaw_config_path_override: Optional[Path] = None
        self._workspace_binding: Optional[ExecutorWorkspaceBinding] = None
        self._runtime_executor_context: Optional[Any] = None
        self._runtime_runner_agent_id: Optional[str] = None
        self._runtime_workspace_previous_cwd_override: Optional[str] = None
        self._strict_planning_binding: Optional[ExecutorWorkspaceBinding] = None
        self.runtime_configuration = runtime_configuration
        self.backend_role: Optional[str] = (
            runtime_configuration.role.value if runtime_configuration else None
        )
        self._safety_prompt_injected = False
        self.openclaw_session_key: Optional[str] = None
        self._task_session_id: Optional[str] = None
        self._last_selected_openclaw_agent_id: Optional[str] = None
        self._strict_provider_controls: Optional[Dict[str, Any]] = None
        self._active_planning_provider_evidence = None
        self.process: Optional[subprocess.Popen] = None
        backend_name = (
            runtime_configuration.backend_name
            if runtime_configuration
            else get_effective_agent_backend(settings.AGENT_BACKEND, db=db)
        )
        self.backend_descriptor: BackendDescriptor = get_backend_descriptor(
            backend_name
        )
        # Initialize checkpoint service
        from app.services.workspace.checkpoint_service import CheckpointService

        self.checkpoint_service = CheckpointService(db)

    def get_backend_metadata(self) -> Dict[str, Any]:
        """Return normalized backend metadata for logs, APIs, and orchestration."""

        model_family = self._model_family_for_role()
        adaptation_profile = self._adaptation_profile_for_role(model_family)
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

    def _model_family_for_role(self) -> str:
        if self.runtime_configuration and self.runtime_configuration.model_family:
            return self.runtime_configuration.model_family
        # Stage A migration fallback for legacy unscoped/direct adapter
        # construction. Explicit role factory calls always supply the full
        # RoleRuntimeConfiguration first.
        role_model = ""
        if self.backend_role == "planning":
            role_model = settings.PLANNER_MODEL
        elif self.backend_role == "debug_repair":
            role_model = settings.DEBUG_REPAIR_MODEL
        elif self.backend_role == "execution":
            role_model = settings.EXECUTION_MODEL or settings.OLLAMA_AGENT_MODEL
        return str(role_model or "").strip() or get_effective_agent_model_family(
            settings.AGENT_MODEL, db=self.db
        )

    def _require_supported_enforcement_route(self) -> None:
        """Refuse opaque OpenClaw provider work before process dispatch."""

        from app.services.execution.workflow_lifecycle import (
            WorkflowEnforcementUnsupported,
            enforcement_enabled,
            require_supported_provider_route,
        )

        if not enforcement_enabled():
            return
        descriptor = getattr(self, "backend_descriptor", None)
        configuration = getattr(self, "runtime_configuration", None)
        backend = str(
            getattr(descriptor, "name", None)
            or getattr(configuration, "backend_name", None)
            or ""
        ).strip()
        if not backend:
            raise WorkflowEnforcementUnsupported(
                runtime_role=str(getattr(self, "backend_role", None) or "legacy"),
                backend="unresolved",
            )
        require_supported_provider_route(
            backend=backend,
            runtime_role=str(getattr(self, "backend_role", None) or "legacy"),
        )

    @staticmethod
    def _runtime_openclaw_model_ref_from_config(
        config: Dict[str, Any], model_family: str
    ) -> str:
        """Resolve one role model to OpenClaw's explicit provider/model ref.

        The role runtime configuration owns the requested model. OpenClaw's
        catalog is used only to qualify an unqualified model ID; persistent
        agent/default model fields never participate in this resolution.
        """

        requested = str(model_family or "").strip()
        if not requested:
            raise OpenClawProviderControlError(
                "OpenClaw runtime model is empty; refusing persistent/default "
                "model authority"
            )
        # ``local`` is the historical application-level alias.  The
        # credential-minimized runtime contract has one supported local route,
        # so normalize that alias before consulting the provider catalog.  Do
        # not resolve arbitrary catalog entries: an absent qwen-local entry
        # still fails closed below.
        if requested == "local":
            requested = "qwen-local"
        providers = (config.get("models") or {}).get("providers") or {}
        if "/" in requested:
            provider_name, model_id = requested.split("/", 1)
            provider = providers.get(provider_name)
            model_exists = any(
                isinstance(model, dict)
                and str(model.get("id") or "").strip() == model_id
                for model in (provider or {}).get("models", [])
            )
            if not model_exists:
                raise OpenClawProviderControlError(
                    f"Runtime model {requested!r} has no OpenClaw provider "
                    "catalog entry"
                )
            return f"{provider_name}/{model_id}"

        matches = []
        for provider_name, provider in providers.items():
            for model in (provider or {}).get("models", []):
                if (
                    isinstance(model, dict)
                    and str(model.get("id") or "").strip() == requested
                ):
                    matches.append(f"{provider_name}/{requested}")
        if len(matches) != 1:
            raise OpenClawProviderControlError(
                f"Runtime model {requested!r} does not resolve to one OpenClaw "
                f"provider/model catalog entry: {matches}"
            )
        return matches[0]

    def _runtime_openclaw_model_ref(self, config_path: Path) -> Optional[str]:
        runtime_configuration = getattr(self, "runtime_configuration", None)
        if runtime_configuration is None:
            return None
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            raise OpenClawProviderControlError(
                "Unable to read OpenClaw configuration for runtime model binding"
            ) from exc
        return self._runtime_openclaw_model_ref_from_config(
            config,
            runtime_configuration.model_family,
        )

    def _adaptation_profile_for_role(self, model_family: str):
        if self.runtime_configuration and self.runtime_configuration.adaptation_profile:
            return get_adaptation_profile(self.runtime_configuration.adaptation_profile)
        # Stage A migration fallback for legacy unscoped/direct adapter calls.
        return resolve_adaptation_profile(
            backend=self.backend_descriptor.name,
            model_family=model_family,
        )

    def normalize_execution_result(
        self,
        result: Dict[str, Any],
        *,
        role: str = "execution",
        duration_seconds: float = 0.0,
    ) -> RuntimeBackendResult:
        """Normalize OpenClaw execution output into the shared backend contract."""

        return normalize_openclaw_execution_result(
            result,
            backend_id=self.backend_descriptor.name,
            role=role,
            duration_seconds=duration_seconds,
        )

    def describe_interface(self) -> AgentInterfaceDescriptor:
        model_family = self._model_family_for_role()
        profile = self._adaptation_profile_for_role(model_family)
        return AgentInterfaceDescriptor(
            backend=self.backend_descriptor.name,
            model_family=model_family,
            planning_prompt_template="assemble_planning_prompt",
            execution_prompt_template="assemble_execution_prompt",
            prompt_dialect=profile.prompt_dialect,
            tool_capability_map={
                "shell": True,
                "filesystem": True,
                "checkpoint_resume": bool(
                    self.backend_descriptor.capabilities.supports_checkpoint_resume
                ),
                "streaming": bool(
                    self.backend_descriptor.capabilities.supports_streaming
                ),
            },
            tool_shape=profile.tool_shape,
            preferred_retry_strategy=RetryStrategy(
                planning="minimal_prompt_then_repair",
                execution="compact_prompt_then_debug",
                completion="repair_step_then_revalidate",
            ),
            context_window_policy=ContextWindowPolicy(
                max_input_tokens=self.backend_descriptor.capabilities.max_context_tokens,
                overflow_strategy="retry_compact",
                compaction_strategy=profile.context_window_policy,
            ),
        )

    def build_cli_agent_command(
        self,
        prompt: str,
        *,
        source_brain: str = "local",
        timeout_seconds: int = 180,
        session_prefix: str = "planning",
        strict_provider_result: bool = False,
    ) -> List[str]:
        """Build a one-shot CLI agent command for synchronous planning-style tasks."""

        cmd = self._resolve_openclaw_command()
        runtime_session_key = f"{session_prefix}-{int(time.time())}"
        if session_prefix.startswith("planning"):
            runtime_session_key += f"-{uuid.uuid4().hex[:12]}"
            self._bind_planning_session_main_key(runtime_session_key)
        if strict_provider_result:
            full_cmd = self._build_openclaw_agent_command(
                cmd,
                cwd=self._resolve_execution_cwd(),
                strict_provider_result=True,
            )
        else:
            full_cmd = self._build_openclaw_agent_command(
                cmd, cwd=self._resolve_execution_cwd()
            )
        if source_brain == "local":
            full_cmd.append("--local")
        full_cmd.extend(
            [
                "--session-id",
                runtime_session_key,
                "--message",
                prompt,
                "--json",
                "--timeout",
                str(timeout_seconds),
            ]
        )
        if strict_provider_result:
            full_cmd.extend(["--thinking", "off"])
        return full_cmd

    def _bind_planning_session_main_key(self, runtime_session_key: str) -> None:
        """Isolate this planning invocation's OpenClaw conversation history.

        Phase 26E-8: OpenClaw 2026.4.10 normalizes ``session.mainKey`` to
        ``"main"`` at config load (``applySessionDefaults``), so the unique
        main-key binding alone cannot isolate history -- an explicit-agent
        run still resolves ``agent:<id>:main`` in the persistent session
        store and reuses the transcript file pinned there. Binding
        ``session.store`` to a fresh per-invocation path inside the
        ephemeral binding directory is the boundary OpenClaw honors: the
        empty store has no entry, so the run creates a new transcript named
        by ``--session-id`` and the response ``meta.agentMeta.sessionId``
        (the transcript header id) equals the generated invocation ID. The
        unique ``mainKey`` binding is kept for forward compatibility with
        OpenClaw versions that honor it.
        """

        config_path = getattr(self, "_openclaw_config_path_override", None)
        if config_path is None:
            return
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        session_config = config.setdefault("session", {})
        session_config["mainKey"] = runtime_session_key
        session_config["store"] = str(
            Path(config_path).parent
            / f"planning-session-store-{runtime_session_key}.json"
        )
        Path(config_path).write_text(json.dumps(config, indent=2), encoding="utf-8")

    def _openclaw_config_path(self) -> Path:
        # Phase 23D: an active runtime-workspace binding takes priority --
        # it points at an ephemeral, per-invocation config copy, never at
        # the real ~/.openclaw/openclaw.json (see bind_runtime_workspace()).
        config_path_override = getattr(self, "_openclaw_config_path_override", None)
        if config_path_override:
            return config_path_override
        configured = os.environ.get("OPENCLAW_CONFIG_PATH", "").strip()
        if configured:
            return Path(configured).expanduser()
        state_dir = os.environ.get("OPENCLAW_STATE_DIR", "").strip()
        if state_dir:
            return Path(state_dir).expanduser() / "openclaw.json"
        return Path.home() / ".openclaw" / "openclaw.json"

    @staticmethod
    def _paths_same(left: str, right: str) -> bool:
        try:
            return (
                Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
            )
        except Exception:
            return False

    def _build_openclaw_agent_command(
        self,
        base_command: List[str],
        *,
        cwd: Optional[str],
        strict_provider_result: bool = False,
    ) -> List[str]:
        """Select the explicitly bound invocation agent for the Runtime Workspace.

        Sandboxed dispatch must have a binding created by the executor seam.
        The binding supplies a synthetic invocation-only identity, so no
        persistent Project or runner identity participates in selection.
        """

        full_cmd = [*base_command, "agent"]

        def _fail(message: str) -> None:
            self._last_selected_openclaw_agent_id = None
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                {
                    "diagnostic_category": "execution_failure",
                    "runtime_status": "failed",
                },
                level="ERROR",
                failure_category="runtime_error",
            )
            raise OpenClawAgentSelectionError(message)

        if not cwd:
            _fail(
                "OpenClaw invocation has no Runtime Workspace cwd; refusing "
                "default or implicit agent selection."
            )

        try:
            config = json.loads(
                self._openclaw_config_path().read_text(encoding="utf-8")
            )
        except (OSError, TypeError, ValueError) as exc:
            _fail(f"Unable to read OpenClaw configuration for runner selection: {exc}")

        runtime_context = getattr(self, "_runtime_executor_context", None)
        strict_binding = getattr(self, "_strict_planning_binding", None) is not None
        if runtime_context is None and not strict_binding:
            _fail(
                "OpenClaw invocation has no Runtime Workspace binding; refusing "
                "direct ProjectRoot or default-agent execution."
            )

        if runtime_context is not None:
            binding = getattr(self, "_workspace_binding", None)
            if binding is None:
                _fail(
                    "OpenClaw Runtime Workspace has no ephemeral binding; "
                    "refusing persistent/default agent selection."
                )
            agent_id = str(getattr(binding, "agent_id", "") or "").strip()
            if not agent_id:
                _fail(
                    "Ephemeral OpenClaw binding has no selected invocation agent; "
                    "refusing fallback selection."
                )
        else:
            agent_id = str(
                getattr(self, "_last_selected_openclaw_agent_id", "") or ""
            ).strip()
            if not agent_id:
                _fail(
                    "Strict OpenClaw planning has no explicitly selected agent; "
                    "refusing fallback selection."
                )

        selected_agent = next(
            (
                agent
                for agent in (config.get("agents") or {}).get("list") or []
                if isinstance(agent, dict)
                and str(agent.get("id") or "").strip() == agent_id
            ),
            None,
        )
        if selected_agent is None:
            _fail(
                f"Explicit OpenClaw runner agent {agent_id!r} is not present in "
                "the active configuration; refusing fallback selection."
            )
        if not self._paths_same(str(selected_agent.get("workspace") or ""), cwd):
            _fail(
                "Selected OpenClaw runner workspace does not match the declared "
                f"Runtime Workspace: expected {cwd}, got "
                f"{selected_agent.get('workspace')}"
            )
        binding_agent_id = str(
            getattr(getattr(self, "_workspace_binding", None), "agent_id", "") or ""
        ).strip()
        if binding_agent_id and binding_agent_id != agent_id:
            _fail(
                f"Ephemeral binding selected agent {binding_agent_id!r}, but "
                f"explicit runner selection resolved {agent_id!r}"
            )
        self._last_selected_openclaw_agent_id = agent_id
        full_cmd.extend(["--agent", agent_id])
        return full_cmd

    def _apply_discovery_tool_suppression(
        self, diagnostic_label: Optional[str]
    ) -> None:
        """Deny OpenClaw tools for the one bounded discovery invocation.

        OpenClaw's supported per-agent ``tools.deny`` policy is applied only
        to the existing ephemeral workspace binding.  Never write the
        persistent config, and fail closed if discovery is not bound to that
        ephemeral copy.
        """

        if diagnostic_label != "PLANNING_DISCOVERY":
            return
        binding = getattr(self, "_workspace_binding", None)
        config_path = getattr(self, "_openclaw_config_path_override", None)
        if binding is None or config_path != binding.config_path:
            raise OpenClawSessionError(
                "Bounded discovery requires an ephemeral OpenClaw config before "
                "native tools can be suppressed"
            )
        try:
            config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            raise OpenClawSessionError(
                "Unable to read the ephemeral OpenClaw config for discovery"
            ) from exc
        agents = (config.get("agents") or {}).get("list") or []
        selected = next(
            (
                agent
                for agent in agents
                if isinstance(agent, dict)
                and str(agent.get("id") or "").strip() == binding.agent_id
            ),
            None,
        )
        if selected is None:
            raise OpenClawSessionError(
                "The ephemeral OpenClaw config lost the selected discovery agent"
            )
        existing_tools = selected.get("tools")
        if existing_tools is not None and not isinstance(existing_tools, dict):
            raise OpenClawSessionError(
                "The selected discovery agent has an invalid OpenClaw tool policy"
            )
        selected["tools"] = {**dict(existing_tools or {}), "deny": ["*"]}
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    def bind_runtime_workspace(
        self, context: Optional[Any], *, runner_agent_id: Optional[str] = None
    ) -> None:
        """Bind this session's OpenClaw execution to a Runtime Executor
        Context (Phase 23D/ORS1).

        No-op when ``context`` is ``None`` or not sandboxed. Sandboxed
        dispatch creates an ephemeral synthetic agent in a private config
        copy, binds it to the Runtime Workspace, and pins the exact role
        model with no fallbacks. ``runner_agent_id`` is accepted for source
        compatibility but is intentionally not an authority input.
        """
        if context is None or not getattr(context, "is_sandboxed", False):
            return
        real_config_path = self._openclaw_config_path()
        try:
            model_ref = self._runtime_openclaw_model_ref(real_config_path)
            self._workspace_binding = bind_openclaw_workspace(
                context,
                real_config_path=real_config_path,
                model_ref=model_ref,
            )
        except ExecutorWorkspaceBindingError as exc:
            error = OpenClawAgentSelectionError(str(exc))
            error.runtime_diagnostics = {
                "failure_category": "runtime_workspace_binding_mismatch",
                "project_workspace": str(getattr(context, "project_workspace", "")),
                "runtime_workspace": str(getattr(context, "runtime_workspace", "")),
                "binding_config_path": str(real_config_path),
            }
            raise error from exc
        self._runtime_workspace_previous_cwd_override = self.execution_cwd_override
        self._openclaw_config_path_override = self._workspace_binding.config_path
        self._runtime_executor_context = context
        self._runtime_runner_agent_id = self._workspace_binding.agent_id
        # The binding owns both provider configuration/state and the
        # subprocess cwd. Keeping these on the same service prevents a fresh
        # nested repair runtime from resolving its cwd back to the canonical
        # Project Workspace.
        self.execution_cwd_override = str(context.runtime_workspace)

    def _configured_strict_planning_agent_id(self) -> Optional[str]:
        configured = os.environ.get(
            "ORCHESTRATOR_OPENCLAW_PROTOCOL_V2_PLANNING_AGENT", ""
        ).strip()
        if configured:
            return configured
        try:
            config = json.loads(
                self._openclaw_config_path().read_text(encoding="utf-8")
            )
        except (OSError, TypeError, ValueError):
            return None
        defaults = (config.get("agents") or {}).get("defaults") or {}
        value = defaults.get("protocolV2PlanningAgent")
        return str(value).strip() if value else None

    def _bind_dedicated_strict_planning_agent(
        self, runtime_workspace: Path, agent_id: str
    ) -> None:
        """Bind an explicitly configured dedicated planning agent.

        This is Option A of the Protocol v2 isolation contract.  The agent
        identity must already exist in the operator config; this method only
        copies that config and rewrites its workspace/session store for one
        invocation.  It never creates an agent identity or changes persistent
        OpenClaw state.
        """

        if getattr(self, "_strict_planning_binding", None) is not None:
            raise OpenClawAgentSelectionError(
                "A dedicated Protocol v2 planning binding is already active; "
                "refusing a second owner"
            )
        real_config_path = self._openclaw_config_path()
        try:
            config = json.loads(real_config_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            raise OpenClawAgentSelectionError(
                "Unable to read configured Protocol v2 planning agent"
            ) from exc
        agents = (config.get("agents") or {}).get("list") or []
        selected = next(
            (
                agent
                for agent in agents
                if isinstance(agent, dict)
                and str(agent.get("id") or "").strip() == agent_id
            ),
            None,
        )
        if selected is None:
            raise OpenClawAgentSelectionError(
                f"Configured Protocol v2 planning agent {agent_id!r} does not exist"
            )
        model_ref = None
        runtime_configuration = getattr(self, "runtime_configuration", None)
        if runtime_configuration is not None:
            model_ref = self._runtime_openclaw_model_ref_from_config(
                config,
                runtime_configuration.model_family,
            )

        def build_config(binding_dir: Path) -> Dict[str, Any]:
            agent_dir = binding_dir / "agent"
            agent_dir.mkdir(mode=0o700)
            if model_ref is None:
                raise OpenClawAgentSelectionError(
                    "Dedicated Protocol v2 planning requires an explicit runtime model"
                )
            projected = project_local_openclaw_config(
                config,
                model_ref=model_ref,
                agent_id=agent_id,
                runtime_workspace=Path(runtime_workspace),
                agent_dir=agent_dir,
                state_dir=binding_dir / "state",
            )
            write_projected_local_auth_profile(agent_dir, projected)
            return projected

        # Phase 37 Pre-B-F2C: same managed lifecycle as the runtime binding
        # (managed root, flock, metadata, 0600 config, forced-termination
        # release, reconciler visibility). Only the projected local provider
        # credential is written as a binding-local auth profile.
        try:
            binding = create_managed_binding(
                agent_id=agent_id,
                task_execution_id=getattr(self, "task_execution_id", None),
                build_config=build_config,
            )
        except ExecutorWorkspaceBindingError as exc:
            raise OpenClawAgentSelectionError(str(exc)) from exc
        self._strict_planning_binding = binding
        self._openclaw_config_path_override = binding.config_path
        self._last_selected_openclaw_agent_id = agent_id

    def _release_dedicated_strict_planning_agent(self) -> None:
        binding = getattr(self, "_strict_planning_binding", None)
        if binding is None:
            return
        binding.release()
        self._strict_planning_binding = None
        if self._workspace_binding is None:
            self._openclaw_config_path_override = None

    def release_runtime_workspace_binding(self) -> None:
        """Discard the ephemeral config copy from ``bind_runtime_workspace``.

        Never raises -- safe to call unconditionally from a `finally` block,
        including when no binding was ever established.
        """
        if getattr(self, "_workspace_binding", None) is None:
            return
        self._workspace_binding.release()
        self._workspace_binding = None
        self._openclaw_config_path_override = None
        self._runtime_executor_context = None
        self._runtime_runner_agent_id = None
        self.execution_cwd_override = self._runtime_workspace_previous_cwd_override
        self._runtime_workspace_previous_cwd_override = None

    @property
    def runtime_executor_context(self) -> Optional[Any]:
        """Return the invocation context used for role-runtime propagation."""

        return self._runtime_executor_context

    def _require_protected_provider_execution(self) -> None:
        """Fail closed before a provider-native execution child is spawned."""

        from app.services.orchestration.execution.sandbox_gateway import (
            SandboxLocalExecutionRefused,
            require_protected_provider_execution,
        )

        try:
            descriptor = getattr(self, "backend_descriptor", None)
            require_protected_provider_execution(
                backend_name=getattr(descriptor, "name", ""),
                backend_role=getattr(self, "backend_role", None),
                supports_tool_execution=bool(
                    getattr(
                        getattr(descriptor, "capabilities", None),
                        "supports_tool_execution",
                        False,
                    )
                ),
            )
        except SandboxLocalExecutionRefused as exc:
            error = OpenClawSessionError(str(exc))
            descriptor = getattr(self, "backend_descriptor", None)
            error.runtime_diagnostics = {
                "failure_category": "containment_unavailable",
                "execution_kind": "not_started",
                "local_fallback_prevented": True,
                "backend": getattr(descriptor, "name", None),
                "backend_role": getattr(self, "backend_role", None),
            }
            raise error from exc

    def _validate_runtime_invocation_boundary(self, cwd: Optional[str]) -> None:
        """Prove a sandboxed invocation cannot silently fall back to canonical."""

        runtime_context = getattr(self, "_runtime_executor_context", None)
        if (
            runtime_context is not None
            and getattr(runtime_context, "is_sandboxed", False)
            and not self.execution_cwd_override
        ):
            expected = Path(runtime_context.runtime_workspace).expanduser().resolve()
            actual = Path(cwd).expanduser().resolve() if cwd else None
            error = OpenClawWorkspaceBindingError(
                "Sandboxed OpenClaw invocation has no Runtime Workspace cwd binding"
            )
            error.runtime_diagnostics = {
                "failure_category": "runtime_workspace_binding_mismatch",
                "runtime_role": self.backend_role,
                "invocation_stage": "provider_initialization",
                "expected_workspace": str(expected),
                "effective_workspace": str(actual) if actual is not None else None,
                "config_path": (
                    str(self._openclaw_config_path_override)
                    if self._openclaw_config_path_override
                    else None
                ),
                "state_directory": (
                    (self._workspace_binding.environment or {}).get(
                        "OPENCLAW_STATE_DIR"
                    )
                    if self._workspace_binding is not None
                    else None
                ),
                "binding_lifecycle_state": (
                    "config_bound_cwd_missing"
                    if self._workspace_binding is not None
                    else "context_present_binding_missing"
                ),
            }
            raise error

        if not self.execution_cwd_override:
            return
        expected = Path(self.execution_cwd_override).expanduser().resolve()
        actual = Path(cwd).expanduser().resolve() if cwd else None

        def _diagnostics(**extra: Any) -> Dict[str, Any]:
            binding = getattr(self, "_workspace_binding", None)
            details: Dict[str, Any] = {
                "failure_category": "runtime_workspace_binding_mismatch",
                "runtime_role": self.backend_role,
                "invocation_stage": "provider_initialization",
                "expected_workspace": str(expected),
                "effective_workspace": str(actual) if actual is not None else None,
                "config_path": (
                    str(self._openclaw_config_path_override)
                    if self._openclaw_config_path_override
                    else None
                ),
                "state_directory": (
                    (binding.environment or {}).get("OPENCLAW_STATE_DIR")
                    if binding is not None
                    else None
                ),
                "binding_lifecycle_state": (
                    "bound" if binding is not None else "released_or_missing"
                ),
            }
            details.update(extra)
            return details

        if actual != expected:
            error = OpenClawWorkspaceBindingError(
                "OpenClaw invocation cwd does not match the declared Runtime "
                f"Workspace: expected {expected}, got {actual}"
            )
            error.runtime_diagnostics = _diagnostics(
                expected_runtime_workspace=str(expected),
                effective_cwd=str(actual) if actual is not None else None,
                canonical_workspace=str(
                    self._resolve_project_root_for_workspace_guard() or ""
                ),
            )
            raise error
        if (
            self._workspace_binding is None
            and getattr(self, "_strict_planning_binding", None) is None
        ) or not self._openclaw_config_path_override:
            error = OpenClawWorkspaceBindingError(
                "Sandboxed OpenClaw invocation has no ephemeral workspace binding"
            )
            error.runtime_diagnostics = _diagnostics(
                expected_runtime_workspace=str(expected),
                effective_cwd=str(actual) if actual is not None else None,
                binding_present=False,
            )
            raise error

        try:
            config = json.loads(
                self._openclaw_config_path_override.read_text(encoding="utf-8")
            )
            agent = next(
                item
                for item in (config.get("agents") or {}).get("list") or []
                if isinstance(item, dict)
                and str(item.get("id") or "").strip()
                == str(self._last_selected_openclaw_agent_id or "").strip()
            )
        except (OSError, StopIteration, TypeError, ValueError) as exc:
            error = OpenClawWorkspaceBindingError(
                "Unable to prove the selected OpenClaw agent is bound to the "
                "declared Runtime Workspace"
            )
            error.runtime_diagnostics = _diagnostics(
                expected_runtime_workspace=str(expected),
                effective_cwd=str(actual) if actual is not None else None,
                binding_config_path=str(self._openclaw_config_path_override),
                binding_validation_error=str(exc),
            )
            raise error
        if not self._paths_same(str(agent.get("workspace") or ""), str(expected)):
            error = OpenClawWorkspaceBindingError(
                "Selected OpenClaw agent workspace does not match the declared "
                "Runtime Workspace"
            )
            error.runtime_diagnostics = _diagnostics(
                expected_runtime_workspace=str(expected),
                effective_cwd=str(actual) if actual is not None else None,
                selected_agent=self._last_selected_openclaw_agent_id,
                selected_agent_workspace=agent.get("workspace"),
            )
            raise error

    def _configure_strict_provider_controls(self, agent_id: str) -> Dict[str, Any]:
        """Apply Protocol v2 controls to the ephemeral OpenClaw config.

        OpenClaw 2026.4.10 has no CLI flags for sampling or Qwen reasoning.
        Its OpenAI-compatible model adapter does propagate
        ``chat_template_kwargs.enable_thinking`` when the model compatibility
        mode is ``qwen-chat-template``.  Strict planning therefore mutates
        only the per-invocation config copy created by workspace binding.
        """

        # Fail closed unless the override is the active binding's own copy;
        # never fall back to OPENCLAW_CONFIG_PATH or the persistent config.
        bound_paths = set()
        binding = getattr(self, "_workspace_binding", None)
        if binding is not None:
            bound_paths.add(Path(binding.config_path))
        planning_binding = getattr(self, "_strict_planning_binding", None)
        if planning_binding is not None:
            bound_paths.add(Path(planning_binding.config_path))
        config_path = getattr(self, "_openclaw_config_path_override", None)
        if config_path is None or Path(config_path) not in bound_paths:
            raise OpenClawProviderControlError(
                "Strict planning controls require the active ephemeral OpenClaw config"
            )
        config_path = Path(config_path)
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as exc:
            raise OpenClawProviderControlError(
                "Unable to read the ephemeral OpenClaw config for strict planning"
            ) from exc

        agents = (config.get("agents") or {}).get("list") or []
        selected = next(
            (
                agent
                for agent in agents
                if isinstance(agent, dict)
                and str(agent.get("id") or "").strip() == agent_id
            ),
            None,
        )
        if selected is None:
            raise OpenClawAgentSelectionError(
                f"Selected Protocol v2 planning agent {agent_id!r} is not configured"
            )

        params = dict(selected.get("params") or {})
        params["temperature"] = 0
        params["maxTokens"] = STRICT_PROVIDER_MAX_OUTPUT_TOKENS
        selected["params"] = params

        defaults = (config.get("agents") or {}).get("defaults") or {}
        memory_search = defaults.get("memorySearch")
        if isinstance(memory_search, dict):
            defaults["memorySearch"] = {**memory_search, "enabled": False}
        runtime_configuration = getattr(self, "runtime_configuration", None)
        model_ref = (
            self._runtime_openclaw_model_ref_from_config(
                config,
                runtime_configuration.model_family,
            )
            if runtime_configuration is not None
            else selected.get("model") or defaults.get("model")
        )
        if isinstance(model_ref, dict):
            model_ref = model_ref.get("primary") or model_ref.get("id")
        model_ref = str(model_ref or "").strip()
        provider_name, separator, model_id = model_ref.partition("/")
        if not separator:
            provider_name, model_id = "openai", model_ref
        provider_config = ((config.get("models") or {}).get("providers") or {}).get(
            provider_name
        )
        model_entry = next(
            (
                model
                for model in (provider_config or {}).get("models", [])
                if isinstance(model, dict)
                and str(model.get("id") or "").strip() == model_id
            ),
            None,
        )
        if model_entry is None:
            raise OpenClawProviderControlError(
                f"Configured planning model {model_ref!r} has no model compatibility entry"
            )

        compat = dict(model_entry.get("compat") or {})
        thinking_format = str(compat.get("thinkingFormat") or "").strip()
        model_is_qwen = "qwen" in model_id.lower()
        if model_is_qwen:
            # This is the pinned pi-ai boundary that emits the provider-level
            # enable_thinking=false request parameter for --thinking off.
            compat["thinkingFormat"] = "qwen-chat-template"
            reasoning_parameter = "chat_template_kwargs.enable_thinking=false"
        elif thinking_format in {
            "openai",
            "openrouter",
            "zai",
            "qwen",
            "qwen-chat-template",
        }:
            reasoning_parameter = (
                "enable_thinking=false"
                if thinking_format in {"zai", "qwen"}
                else "chat_template_kwargs.enable_thinking=false"
            )
        else:
            raise OpenClawProviderControlError(
                "Pinned OpenClaw cannot prove reasoning disablement for the configured "
                f"model {model_ref!r}; no compatible reasoning request format is configured"
            )
        model_entry["compat"] = compat
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        controls = {
            "openclaw_version": PINNED_OPENCLAW_VERSION,
            "agent_id": agent_id,
            "model": model_ref,
            "reasoning_disabled": True,
            "reasoning_request_parameter": reasoning_parameter,
            "memory_search_enabled": False,
            "temperature": 0,
            "max_output_tokens": STRICT_PROVIDER_MAX_OUTPUT_TOKENS,
            "top_p": {
                "configured": False,
                "status": "unsupported_by_pinned_openclaw_cli_adapter",
            },
            "stop": {
                "configured": False,
                "status": "provider_envelope_boundary_only",
            },
            "response_format": {
                "configured": False,
                "status": "openclaw_json_envelope_is_adapter_boundary",
            },
        }
        self._strict_provider_controls = controls
        return controls

    def _runtime_result_contract(self) -> Dict[str, Any]:
        project_workspace = None
        project_id = None
        if self.task_model and self.task_model.project_id:
            project_id = self.task_model.project_id
            project_model = (
                self.db.query(Project).filter(Project.id == project_id).first()
            )
            if project_model is not None:
                project_workspace = str(
                    resolve_project_workspace_path(
                        project_model.workspace_path, project_model.name
                    ).resolve()
                )
        runtime_workspace = self.execution_cwd_override or self._resolve_execution_cwd()
        return {
            "schema": "openclaw.runtime_result.v1",
            "executor": self.backend_descriptor.name,
            "project_id": project_id,
            "task_id": self.task_id,
            "task_execution_id": self.task_execution_id,
            "project_workspace": project_workspace,
            "runtime_workspace": runtime_workspace,
            "runtime_workspace_enabled": bool(self.execution_cwd_override),
            "openclaw_config_path": (
                str(self._openclaw_config_path_override)
                if self._openclaw_config_path_override
                else None
            ),
            "openclaw_state_dir": (
                self._workspace_binding.environment.get("OPENCLAW_STATE_DIR")
                if self._workspace_binding is not None
                else None
            ),
            "workspace_binding_category": (
                "runtime_workspace_bound"
                if self._workspace_binding is not None
                else "canonical_or_unbound"
            ),
        }

    def _apply_workspace_binding_env(self, env: Dict[str, str]) -> Dict[str, str]:
        """Propagate an active runtime-workspace binding's config path to a
        subprocess's environment via ``OPENCLAW_CONFIG_PATH``.

        The parent process resolves the same ephemeral config via
        ``_openclaw_config_path()`` (for agent selection); the child
        `openclaw` CLI process must resolve the identical file so the agent
        id passed with ``--agent`` maps to the Runtime Workspace there too,
        not the real, persistent config.
        """
        binding = getattr(self, "_workspace_binding", None)
        planning_binding = getattr(self, "_strict_planning_binding", None)
        if binding is not None or planning_binding is not None:
            env = restricted_openclaw_environment(env)
        if binding is not None:
            env.update(binding.environment)
        elif (
            getattr(self, "_openclaw_config_path_override", None)
            and planning_binding is not None
        ):
            # Dedicated Protocol v2 planning (Phase 37 Pre-B-F2C): a managed
            # ExecutorWorkspaceBinding whose OPENCLAW_CONFIG_PATH is the same
            # file as the override and whose state dir is invocation-local.
            env.update(planning_binding.environment)
        return env

    def _workspace_binding_spawn_kwargs(self) -> Dict[str, Any]:
        """Let the OpenClaw child inherit the binding's liveness lock.

        Phase 37 Pre-B-F2B: the child runs in its own session and can outlive
        a SIGKILLed worker; holding the inherited flock keeps its binding
        classified ACTIVE so reconciliation never removes it underneath it.
        """
        binding = getattr(self, "_workspace_binding", None) or getattr(
            self, "_strict_planning_binding", None
        )
        pass_fds = binding.subprocess_pass_fds() if binding is not None else ()
        return {"pass_fds": pass_fds} if pass_fds else {}

    @staticmethod
    def _extract_reported_workspace_dir(*texts: str) -> Optional[str]:
        combined = "\n".join(text for text in texts if text)
        if not combined:
            return None
        pattern = re.compile(r'"workspaceDir"\s*:\s*"([^"]+)"')
        match = pattern.search(combined)
        return match.group(1) if match else None

    @staticmethod
    def _workspace_dir_is_under_project_root(
        reported_workspace_dir: str, project_root: str
    ) -> bool:
        try:
            reported = Path(reported_workspace_dir).expanduser().resolve()
            root = Path(project_root).expanduser().resolve()
            reported.relative_to(root)
            return True
        except Exception:
            return False

    def _apply_reported_workspace_guard(
        self,
        result: Dict[str, Any],
        *,
        reported_workspace_dir: Optional[str],
        expected_project_root: Optional[str],
        execution_started_at_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        if reported_workspace_dir:
            result["reported_workspace_dir"] = reported_workspace_dir
        if result.get("status") != "completed":
            return result

        if (
            reported_workspace_dir
            and expected_project_root
            and not self._workspace_dir_is_under_project_root(
                reported_workspace_dir, expected_project_root
            )
        ):
            error = (
                "OpenClaw reported workspaceDir outside the resolved project root: "
                f"{reported_workspace_dir} (expected under {expected_project_root})"
            )
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.WORKSPACE_GUARD,
                {
                    "diagnostic_category": "workspace_contract_failure",
                    "runtime_status": "failed",
                },
                level="ERROR",
                failure_category="workspace_contract_failure",
            )
            return {
                **result,
                "status": "failed",
                "error": error,
                "workspace_contract_failed": True,
                "expected_project_root": expected_project_root,
            }

        if not reported_workspace_dir and expected_project_root:
            # Phase 22C-0: a completed result with no workspaceDir evidence
            # must not be accepted on the absence of evidence alone (RCA F5:
            # "a completion whose sole workspace evidence is absent is
            # treated as compliant"). Fall back to positive evidence -- did
            # any file under the expected project root actually change
            # during this invocation -- before accepting.
            has_file_evidence = False
            if execution_started_at_epoch is not None:
                try:
                    has_file_evidence = has_recent_file_activity(
                        Path(expected_project_root), execution_started_at_epoch
                    )
                except Exception:
                    has_file_evidence = False
            result["workspace_evidence_source"] = (
                "file_activity_fallback" if has_file_evidence else "none"
            )
            if not has_file_evidence:
                error = (
                    "OpenClaw completed without reporting workspaceDir, and no "
                    "file activity was detected under the expected project root "
                    f"({expected_project_root}) during execution. Missing "
                    "workspace evidence is not treated as success (Phase 22C-0 "
                    "containment)."
                )
                self._log_openclaw_diagnostic(
                    OpenClawDiagnosticEvent.WORKSPACE_GUARD,
                    {
                        "diagnostic_category": "workspace_contract_failure",
                        "runtime_status": "failed",
                    },
                    level="ERROR",
                    failure_category="workspace_contract_failure",
                )
                return {
                    **result,
                    "status": "failed",
                    "error": error,
                    "workspace_contract_failed": True,
                    "workspace_evidence_missing": True,
                    "expected_project_root": expected_project_root,
                }

        return result

    def _record_runtime_pollution(
        self,
        result: Dict[str, Any],
        *,
        expected_project_root: Optional[str],
        pre_execution_top_level: set | Dict[str, Dict[str, Any]],
        runtime_workspace: Optional[str] = None,
        runtime_pre_execution_top_level: Optional[
            set | Dict[str, Dict[str, Any]]
        ] = None,
    ) -> None:
        """Attach runtime-pollution diagnostics to ``result`` (mutates in place).

        Phase 22C-0: detects unexpected top-level artifacts left by this run
        via a before/after diff (not solely the known-scaffold-name list --
        see `runtime_pollution_guard`), plus a separate check for known
        OpenClaw scaffold names already present on disk (persists across
        runs; a single-run diff cannot re-surface pollution an earlier run
        already wrote). This only detects and reports -- it never deletes or
        modifies anything in the project workspace.
        """

        if not expected_project_root:
            return
        try:
            root = Path(expected_project_root)
            runtime_root = (
                Path(runtime_workspace).expanduser().resolve()
                if runtime_workspace
                else root
            )
            canonical_after = snapshot_workspace_entry_evidence(root)
            canonical_pollution = detect_runtime_pollution(
                before=pre_execution_top_level,
                after=canonical_after,
                canonical_root=root,
                runtime_workspace=runtime_root,
            )
            runtime_pollution = None
            if runtime_pre_execution_top_level is not None and runtime_root != root:
                runtime_after = snapshot_workspace_entry_evidence(runtime_root)
                runtime_pollution = detect_runtime_pollution(
                    before=runtime_pre_execution_top_level,
                    after=runtime_after,
                    canonical_root=root,
                    runtime_workspace=runtime_root,
                )
            pollution = dict(runtime_pollution or {})
            pollution["entries"] = list(
                canonical_pollution.get("entries") or []
            ) + list(pollution.get("entries") or [])
            pollution["new_top_level_entries"] = list(
                canonical_pollution.get("new_top_level_entries") or []
            ) + list(pollution.get("new_top_level_entries") or [])
            pollution["known_scaffold_matches"] = list(
                canonical_pollution.get("known_scaffold_matches") or []
            ) + list(pollution.get("known_scaffold_matches") or [])
            pollution["unclassified_new_entries"] = list(
                canonical_pollution.get("unclassified_new_entries") or []
            ) + list(pollution.get("unclassified_new_entries") or [])
            pollution["pollution_detected"] = bool(pollution["entries"])
            pollution["execution_must_stop"] = bool(
                canonical_pollution.get("execution_must_stop")
                or pollution.get("execution_must_stop")
            )
            pollution["category"] = (
                canonical_pollution.get("category")
                if canonical_pollution.get("execution_must_stop")
                else pollution.get("category")
            )
            pollution["canonical_pollution"] = canonical_pollution
            pollution["runtime_pollution"] = runtime_pollution
            pollution["existing_known_scaffold_entries"] = (
                existing_known_scaffold_entries(root)
            )
        except Exception:
            return

        result["runtime_pollution"] = pollution
        if pollution.get("execution_must_stop"):
            result["status"] = "failed"
            result["failure_category"] = "runtime_safety_stop"
            result["error"] = (
                "Provider initialization escaped the declared Runtime Workspace: "
                f"{pollution.get('category') or 'canonical_workspace_pollution_detected'}"
            )
        canonical_entries = list(
            (pollution.get("canonical_pollution") or {}).get("entries") or []
        )
        canonical_scaffolds = [
            entry.get("relative_path")
            for entry in canonical_entries
            if entry.get("creator_boundary") == "canonical_project_root"
            and entry.get("relative_path")
            in (pollution.get("known_scaffold_matches") or [])
        ]
        runtime_scaffolds = [
            entry.get("relative_path")
            for entry in (pollution.get("entries") or [])
            if entry.get("creator_boundary") == "runtime_workspace"
            and entry.get("relative_path")
            in (pollution.get("known_scaffold_matches") or [])
        ]
        if canonical_scaffolds:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.WORKSPACE_GUARD,
                {
                    "diagnostic_category": "runtime_pollution",
                    "pollution_classification": "canonical_scaffold",
                    "pollution_entry_count": len(canonical_scaffolds),
                },
                level="WARN",
            )
        elif runtime_scaffolds:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.WORKSPACE_GUARD,
                {
                    "diagnostic_category": "runtime_pollution",
                    "pollution_classification": "runtime_workspace_scaffold",
                    "pollution_entry_count": len(runtime_scaffolds),
                },
            )
        elif pollution.get("unclassified_new_entries"):
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.WORKSPACE_GUARD,
                {
                    "diagnostic_category": "runtime_pollution",
                    "pollution_classification": "unclassified_entries",
                    "pollution_entry_count": len(pollution["unclassified_new_entries"]),
                },
            )

    @staticmethod
    def _provider_bound_prompt_metadata(
        prompt: str, *, invocation_kind: str
    ) -> Dict[str, Any]:
        """Describe the exact prompt string at the provider boundary."""

        prompt_text = prompt or ""
        return {
            "prompt_stage": "P6_PROVIDER_BOUND_PROMPT",
            "provider_bound_prompt_sha256_12": hashlib.sha256(
                prompt_text.encode("utf-8")
            ).hexdigest()[:12],
            "provider_bound_prompt_chars": len(prompt_text),
            "provider_bound_prompt_token_estimate": (
                OpenClawSessionService._estimate_token_count(prompt_text)
            ),
            "provider_bound_prompt_token_estimator": "ceil_chars_div_4",
            "provider_invocation_kind": invocation_kind,
        }

    @staticmethod
    def _openclaw_invocation_metadata(
        *,
        full_cmd: List[str],
        prompt: str,
        timeout_seconds: int,
        cwd: Optional[str],
        invocation_kind: str,
        isolate_workspace_context: bool = False,
        no_output_timeout_seconds: Optional[int] = None,
        strict_provider_result: bool = False,
        expected_project_root: Optional[str] = None,
        openclaw_version: Optional[str] = None,
        git_containment_active: bool = False,
        provider_controls: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return comparable OpenClaw subprocess metadata without logging prompt text."""

        try:
            agent_index = full_cmd.index("agent")
        except ValueError:
            agent_index = 1 if len(full_cmd) > 1 else 0

        executable_parts = full_cmd[:agent_index] or full_cmd[:1]
        args = full_cmd[agent_index:]
        flags: Dict[str, Any] = {}
        redacted_args: List[str] = []
        index = 0
        while index < len(args):
            token = args[index]
            if token == "--message":
                flags[token] = "<redacted>"
                redacted_args.extend([token, "<redacted>"])
                index += 2
                continue
            if token.startswith("--"):
                next_value = args[index + 1] if index + 1 < len(args) else None
                if next_value is not None and not str(next_value).startswith("--"):
                    flags[token] = next_value
                    redacted_args.extend([token, str(next_value)])
                    index += 2
                else:
                    flags[token] = True
                    redacted_args.append(token)
                    index += 1
                continue
            redacted_args.append(token)
            index += 1

        session_id = str(flags.get("--session-id") or "")
        session_id_shape = re.sub(r"\d", "0", session_id)
        session_id_prefix = (
            session_id.rsplit("-", 1)[0] if "-" in session_id else session_id
        )

        return {
            "invocation_kind": invocation_kind,
            "executable_path": executable_parts[0] if executable_parts else None,
            "executable_args": executable_parts[1:],
            "subcommand": "agent" if "agent" in args else (args[0] if args else None),
            "args_redacted": redacted_args,
            "has_local_flag": "--local" in flags,
            "has_json_flag": "--json" in flags,
            "timeout_arg": str(flags.get("--timeout") or timeout_seconds),
            "session_id_prefix": session_id_prefix,
            "session_id_shape": session_id_shape,
            "cwd": cwd,
            "isolate_workspace_context": isolate_workspace_context,
            "prompt_size": len(prompt or ""),
            "prompt_stage": "P6_PROVIDER_BOUND_PROMPT",
            "prompt_sha256_12": hashlib.sha256(
                (prompt or "").encode("utf-8")
            ).hexdigest()[:12],
            "no_output_timeout_seconds": no_output_timeout_seconds,
            "strict_provider_result": strict_provider_result,
            "provider_controls": provider_controls,
            # Phase 22C-0 diagnostics: make selected agent, resolved project
            # root, OpenClaw version, and git containment status directly
            # readable from run-start identity without reconstructing them
            # from args_redacted.
            "selected_agent": flags.get("--agent"),
            "expected_project_root": expected_project_root,
            "openclaw_version": openclaw_version,
            "git_containment_active": git_containment_active,
        }

    @staticmethod
    def _estimate_token_count(text: str) -> int:
        """Return a deterministic rough token estimate for diagnostics only."""

        if not text:
            return 0
        return max(1, (len(text) + 3) // 4)

    @staticmethod
    def _provider_deadline_remaining(
        started_at: float, timeout_seconds: int, *, now: float | None = None
    ) -> float:
        """Return remaining strict-provider time without resetting on output."""

        observed_at = time.monotonic() if now is None else now
        return max(0.0, started_at + timeout_seconds - observed_at)

    @staticmethod
    def _is_bounded_debug_repair_diagnostic_label(
        diagnostic_label: Optional[str],
    ) -> bool:
        return (
            canonical_diagnostic_label(diagnostic_label)
            == BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL
        )

    @staticmethod
    def _diagnostic_label_architecture(
        diagnostic_label: Optional[str],
    ) -> Optional[str]:
        if OpenClawSessionService._is_bounded_debug_repair_diagnostic_label(
            diagnostic_label
        ):
            return BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL
        return None

    @staticmethod
    def _diagnostic_invocation_kind(diagnostic_label: Optional[str]) -> str:
        """Classify labeled OpenClaw calls without changing the CLI invocation."""

        if OpenClawSessionService._is_bounded_debug_repair_diagnostic_label(
            diagnostic_label
        ):
            return "debug_repair"
        return "planning"

    @staticmethod
    def _diagnostic_timeout_boundary(diagnostic_label: Optional[str]) -> str:
        """Name the owner of an OpenClaw wait timeout for runtime diagnostics."""

        if OpenClawSessionService._is_bounded_debug_repair_diagnostic_label(
            diagnostic_label
        ):
            return "debug_repair_wait_for"
        return "planning_wait_for"

    def _should_use_structured_debug_repair_direct_chat(
        self, diagnostic_label: Optional[str]
    ) -> bool:
        """Compatibility probe retained as a permanently disabled boundary."""

        return False

    @staticmethod
    def _extract_responses_output_text(body: Any) -> str:
        """Extract text from an OpenAI Responses API body."""

        if not isinstance(body, dict):
            return ""
        output_text = body.get("output_text")
        if isinstance(output_text, str):
            return output_text

        parts: list[str] = []
        output = body.get("output")
        if not isinstance(output, list):
            return ""
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for content_item in content:
                if not isinstance(content_item, dict):
                    continue
                text = content_item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)

    @staticmethod
    def _extract_chat_completion_content(body: Any) -> str:
        """Extract assistant content from an OpenAI-compatible chat response."""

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
            return "".join(
                item["text"]
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        return ""

    async def _run_cli_prompt_with_diagnostics(
        self,
        full_cmd: List[str],
        *,
        timeout_seconds: int,
        cwd: Optional[str],
        prompt: str = "",
        invocation_kind: str = "prompt",
        isolate_workspace_context: bool = False,
        no_output_timeout_seconds: Optional[int] = None,
        strict_provider_result: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], Dict[str, Any]]:
        self._require_protected_provider_execution()
        if strict_provider_result and cwd is None:
            raise OpenClawAgentSelectionError(
                "Strict Protocol v2 planning cannot launch without an explicitly "
                "resolved project-scoped agent workspace"
            )
        if cwd is None and (
            self.task_model is not None or self.session_model is not None
        ):
            raise OpenClawSessionError(
                "Refusing to run OpenClaw without a resolved project workspace cwd"
            )
        self._validate_runtime_invocation_boundary(cwd)

        started_at = time.monotonic()
        effective_no_output_timeout_seconds = (
            None if strict_provider_result else no_output_timeout_seconds
        )
        first_output_at: Optional[float] = None
        last_output_at: Optional[float] = None
        previous_output_at: Optional[float] = None
        max_silent_gap: Optional[float] = None
        first_output_logged = False
        activity_state = "startup_wait"
        partial_response_seen = False
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []
        # This one-shot prompt path has no evaluator diagnostic label.
        capture_evaluator_response = False
        stream_captures = (
            {
                "stdout": _CapturedStreamDigest(),
                "stderr": _CapturedStreamDigest(),
            }
            if capture_evaluator_response
            else None
        )
        first_output_event = asyncio.Event()
        response_ready_event = asyncio.Event()
        response_boundary_reached = False

        expected_project_root = self._resolve_project_root_for_workspace_guard()
        subprocess_env, git_guard_shim_dir = build_git_containment_env()
        subprocess_env = self._apply_workspace_binding_env(subprocess_env)

        self._active_planning_provider_evidence = None
        if invocation_kind.startswith("planning"):
            try:
                backend_metadata = self.get_backend_metadata()
                backend = str(backend_metadata.get("backend") or "").strip()
                model = str(backend_metadata.get("model_family") or "").strip() or None
                endpoint = None
                if backend == "openai_chat_completions":
                    endpoint = str(
                        getattr(settings, "PLANNING_DIRECT_BASE_URL", "") or ""
                    ).rstrip("/")
                    if endpoint:
                        endpoint = f"{endpoint}/chat/completions"
                elif backend == "direct_ollama":
                    endpoint = str(
                        getattr(settings, "OLLAMA_BASE_URL", "") or ""
                    ).rstrip("/")
                self._active_planning_provider_evidence = (
                    begin_planning_provider_evidence_from_runtime(
                        self,
                        prompt=prompt,
                        model=model,
                        provider_endpoint_class=endpoint or f"openclaw_cli:{backend}",
                        effective_timeout_seconds=timeout_seconds,
                        transport_timeout_seconds=(
                            timeout_seconds
                            if strict_provider_result
                            else timeout_seconds + 30
                        ),
                        invocation_kind=invocation_kind,
                        provider_api_streaming=None,
                        partial_response_available_in_current_nonstreaming_path=None,
                    )
                )
            except Exception:
                logger.warning(
                    "[OPENCLAW] bounded planning provider evidence could not start"
                )
        diagnostics: Dict[str, Any] = {
            "timeout_seconds": timeout_seconds,
            "timeout_with_cleanup_seconds": (
                timeout_seconds if strict_provider_result else timeout_seconds + 30
            ),
            "provider_deadline_seconds": (
                timeout_seconds if strict_provider_result else None
            ),
            "cleanup_grace_seconds": 5 if strict_provider_result else None,
            "no_output_timeout_seconds": effective_no_output_timeout_seconds,
            "no_output_timeout": False,
            "timed_out": False,
            "cancelled": False,
            "return_code": None,
            "stream_stalled": None,
            "activity_state": activity_state,
            "activity_classification": None,
            "terminal_reason": None,
            "partial_response_seen": False,
            "first_output_delay_seconds": None,
            "response_channel": "none",
            "cleanup_status": "not_started",
            "truncated": False,
            "timeout_boundary": None,
            "response_boundary_reached": False,
            "response_cleanup_return_code": None,
            **self._provider_bound_prompt_metadata(
                prompt, invocation_kind=invocation_kind
            ),
            "provider_invocation_started": False,
            "provider_response_received": False,
            "invocation": self._openclaw_invocation_metadata(
                full_cmd=full_cmd,
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                cwd=cwd,
                invocation_kind=invocation_kind,
                isolate_workspace_context=isolate_workspace_context,
                no_output_timeout_seconds=effective_no_output_timeout_seconds,
                strict_provider_result=strict_provider_result,
                expected_project_root=expected_project_root,
                git_containment_active=git_guard_shim_dir is not None,
                provider_controls=getattr(self, "_strict_provider_controls", None),
            ),
        }

        try:
            subprocess_start_started_at = time.monotonic()
            process = await asyncio.create_subprocess_exec(
                *full_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                limit=self.STREAM_READ_LIMIT,
                cwd=cwd,
                env=subprocess_env,
                start_new_session=True,
                **self._workspace_binding_spawn_kwargs(),
            )
        except BaseException as exc:
            diagnostics["provider_invocation_started"] = False
            diagnostics["provider_response_received"] = False
            evidence = self._finish_active_planning_provider_evidence(
                exception=exc, diagnostics=diagnostics
            )
            diagnostics.update(evidence)
            exc.runtime_diagnostics = diagnostics
            cleanup_git_containment_shim(git_guard_shim_dir)
            raise
        register_process_group(process.pid)
        subprocess_started_at = time.monotonic()
        diagnostics["process_pid"] = process.pid
        diagnostics["provider_invocation_started"] = True
        diagnostics["subprocess_start_seconds"] = round(
            subprocess_started_at - subprocess_start_started_at, 3
        )
        diagnostics["subprocess_started_after_seconds"] = round(
            subprocess_started_at - started_at, 3
        )

        async def cleanup_process() -> None:
            await self._terminate_process_with_bounded_reap(process, diagnostics)

        async def collect_stream(stream, chunks: List[str], stream_name: str) -> None:
            nonlocal first_output_at, last_output_at, previous_output_at
            nonlocal max_silent_gap, first_output_logged, activity_state
            nonlocal partial_response_seen
            while True:
                line = await stream.readline()
                if not line:
                    break

                if stream_captures is not None:
                    stream_captures[stream_name].update(line)

                now = time.monotonic()
                if first_output_at is None:
                    first_output_at = now
                    first_output_event.set()
                    if not first_output_logged:
                        first_output_logged = True
                        first_output_elapsed = round(now - started_at, 3)
                        self._log_openclaw_diagnostic(
                            OpenClawDiagnosticEvent.STREAM_PROGRESS,
                            {
                                "diagnostic_category": (
                                    "slow_inference"
                                    if first_output_elapsed >= 5
                                    else "inference_progress"
                                ),
                                "first_output_after_seconds": first_output_elapsed,
                                "invocation_kind": invocation_kind,
                                "timeout_seconds": timeout_seconds,
                            },
                        )
                if previous_output_at is not None:
                    gap = now - previous_output_at
                    max_silent_gap = (
                        gap if max_silent_gap is None else max(max_silent_gap, gap)
                    )
                previous_output_at = now
                last_output_at = now

                line_text = line.decode("utf-8", errors="replace").strip()
                chunks.append(line_text)

                # A one-shot CLI can leave a reader or descendant alive after
                # it has emitted the complete gateway response.  The parser
                # already treats structured model content as the valid final
                # response contract, so use that boundary to begin normal
                # process-group cleanup instead of waiting for EOF.
                stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
                stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
                partial_response_seen = self._partial_model_content_seen(
                    stdout_text, stderr_text
                )
                if strict_provider_result:
                    response_received = has_verified_openclaw_provider_result(
                        stdout_text, stderr_text
                    )
                else:
                    response_received = self._text_contains_model_content(stdout_text)
                    if not response_received:
                        response_received = bool(
                            self._recover_json_like_output_from_stderr(stderr_text)
                        )
                if response_received:
                    activity_state = "terminal_response"
                    response_ready_event.set()
                elif partial_response_seen:
                    activity_state = "partial_response_wait"
                else:
                    activity_state = "active_output"

                if (
                    stream_name == "stderr"
                    and line_text
                    and self._should_emit_stderr_line(line_text)
                ):
                    self._log_openclaw_diagnostic(
                        OpenClawDiagnosticEvent.OUTPUT_CHUNK,
                        {
                            "stream_channel": stream_name,
                            "stream_byte_count": len(line),
                            "stream_sha256": hashlib.sha256(line).hexdigest(),
                            "response_present": partial_response_seen,
                        },
                        level="WARN",
                    )

        stream_task = asyncio.ensure_future(
            asyncio.gather(
                collect_stream(process.stdout, stdout_chunks, "stdout"),
                collect_stream(process.stderr, stderr_chunks, "stderr"),
            )
        )
        try:
            if effective_no_output_timeout_seconds:
                first_output_task = asyncio.create_task(first_output_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {first_output_task, stream_task},
                        timeout=effective_no_output_timeout_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if first_output_task not in done and stream_task not in done:
                        no_output_elapsed = time.monotonic() - started_at
                        diagnostics["no_output_timeout"] = True
                        diagnostics["timed_out"] = True
                        diagnostics["cancelled"] = True
                        diagnostics["diagnostic_category"] = "silent_inference"
                        diagnostics["timeout_boundary"] = "repair_no_output"
                        diagnostics["no_output_timeout_elapsed_seconds"] = round(
                            no_output_elapsed, 3
                        )
                        if strict_provider_result:
                            await cleanup_process()
                        else:
                            await self._terminate_process_with_bounded_reap(
                                process, diagnostics
                            )
                        diagnostics["return_code"] = process.returncode
                        stream_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await stream_task
                        raise OpenClawNoOutputTimeoutError(
                            (
                                "OpenClaw prompt produced no output before "
                                f"{effective_no_output_timeout_seconds}s"
                            ),
                            diagnostics,
                        )
                finally:
                    first_output_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await first_output_task
            response_ready_task = asyncio.create_task(response_ready_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {stream_task, response_ready_task},
                    timeout=(
                        self._provider_deadline_remaining(started_at, timeout_seconds)
                        if strict_provider_result
                        else timeout_seconds + 30
                    ),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise asyncio.TimeoutError
                response_boundary_reached = (
                    response_ready_task in done and not stream_task.done()
                )
                if response_boundary_reached and not stream_task.done():
                    diagnostics["response_boundary_reached"] = True
                    await cleanup_process()
                    diagnostics["response_cleanup_return_code"] = process.returncode
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stream_task, timeout=5)
                else:
                    await stream_task
                    await asyncio.wait_for(
                        process.wait(),
                        timeout=(
                            self._provider_deadline_remaining(
                                started_at, timeout_seconds
                            )
                            if strict_provider_result
                            else timeout_seconds + 30
                        ),
                    )
                    diagnostics["cleanup_status"] = "completed"
                return_code = process.returncode
            finally:
                response_ready_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await response_ready_task
            diagnostics["return_code"] = return_code
            if response_boundary_reached:
                # Cleanup may necessarily signal the CLI after the successful
                # response.  Keep the established successful response
                # contract while retaining the actual signal result above.
                diagnostics["return_code"] = 0
        except asyncio.TimeoutError:
            diagnostics["timed_out"] = True
            diagnostics["diagnostic_category"] = "timeout"
            diagnostics["timeout_boundary"] = diagnostics.get("timeout_boundary") or (
                "provider_timeout" if strict_provider_result else "process_timeout"
            )
            if strict_provider_result:
                await cleanup_process()
            else:
                await self._terminate_process_with_bounded_reap(process, diagnostics)
            diagnostics["return_code"] = process.returncode
            timeout_error = asyncio.TimeoutError()
            timeout_error.runtime_diagnostics = diagnostics
            raise timeout_error
        except asyncio.CancelledError as exc:
            diagnostics["cancelled"] = True
            diagnostics["timeout_boundary"] = (
                diagnostics.get("timeout_boundary") or "caller_cancelled"
            )
            if strict_provider_result:
                await cleanup_process()
            else:
                await self._terminate_process_with_bounded_reap(process, diagnostics)
            diagnostics["return_code"] = process.returncode
            exc.runtime_diagnostics = diagnostics
            raise
        except Exception:
            # Any other failure (e.g. an oversized stream line) must not leave
            # the child running after the finally below drops its group.
            if process.returncode is None:
                await self._terminate_process_with_bounded_reap(process, diagnostics)
                diagnostics["return_code"] = process.returncode
            raise
        finally:
            unregister_process_group(process.pid)
            stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
            stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
            duration_seconds = time.monotonic() - started_at
            channel_metadata = self._channel_metadata(stdout_text, stderr_text)
            partial_response_seen = self._partial_model_content_seen(
                stdout_text, stderr_text
            )
            response_ready = (
                response_boundary_reached
                or has_verified_openclaw_provider_result(stdout_text, stderr_text)
            )
            activity_classification = self._classify_activity(
                timed_out=bool(diagnostics.get("timed_out")),
                cancelled=bool(diagnostics.get("cancelled")),
                timeout_boundary=diagnostics.get("timeout_boundary"),
                no_output_timeout=bool(diagnostics.get("no_output_timeout")),
                output_started=first_output_at is not None,
                response_ready=response_ready,
                partial_response_seen=partial_response_seen,
                return_code=diagnostics.get("return_code"),
            )
            activity_state = self._activity_state_for_classification(
                activity_classification,
                output_started=first_output_at is not None,
            )
            output_channel = channel_metadata.get("output_channel_used") or "none"
            if output_channel == "none" and partial_response_seen:
                output_channel = "stderr" if stderr_text else "stdout"
            diagnostics.update(
                {
                    "duration_seconds": round(duration_seconds, 3),
                    "first_output_after_seconds": (
                        None
                        if first_output_at is None
                        else round(first_output_at - started_at, 3)
                    ),
                    "last_output_after_seconds": (
                        None
                        if last_output_at is None
                        else round(last_output_at - started_at, 3)
                    ),
                    "max_silent_gap_seconds": (
                        None if max_silent_gap is None else round(max_silent_gap, 3)
                    ),
                    "first_output_delay_seconds": (
                        None
                        if first_output_at is None
                        else round(first_output_at - started_at, 3)
                    ),
                    "stdout_chars": len(stdout_text),
                    "stderr_chars": len(stderr_text),
                    "stdout_lines": len([line for line in stdout_chunks if line]),
                    "stderr_lines": len([line for line in stderr_chunks if line]),
                    **channel_metadata,
                    "output_token_estimate": self._estimate_token_count(
                        f"{stdout_text}\n{stderr_text}".strip()
                    ),
                    "stream_stalled": activity_classification == "partial_stream_stall",
                    "activity_state": activity_state,
                    "activity_classification": activity_classification,
                    "terminal_reason": activity_classification,
                    "partial_response_seen": partial_response_seen,
                    "response_channel": output_channel,
                    "cleanup_status": diagnostics.get("cleanup_status") or "completed",
                    "truncated": "truncated" in f"{stdout_text}\n{stderr_text}".lower(),
                    **self._provider_bound_prompt_metadata(
                        prompt, invocation_kind=invocation_kind
                    ),
                    "provider_invocation_started": True,
                    "provider_response_received": response_ready,
                }
            )
            if stream_captures is not None:
                diagnostics.update(
                    {
                        "stdout_byte_length": stream_captures["stdout"].byte_length,
                        "stderr_byte_length": stream_captures["stderr"].byte_length,
                        "stdout_sha256": stream_captures["stdout"].sha256,
                        "stderr_sha256": stream_captures["stderr"].sha256,
                    }
                )
            if activity_classification == "caller_cancelled":
                diagnostics["diagnostic_category"] = "caller_cancelled"
            if diagnostics.get("diagnostic_category") is None:
                if diagnostics.get("no_output_timeout"):
                    diagnostics["diagnostic_category"] = "silent_inference"
                elif diagnostics.get("timed_out"):
                    diagnostics["diagnostic_category"] = "timeout"
                elif diagnostics.get("return_code") not in {None, 0}:
                    diagnostics["diagnostic_category"] = "provider_failure"
                elif (
                    diagnostics.get("first_output_after_seconds") is not None
                    and diagnostics["first_output_after_seconds"] >= 5
                ):
                    diagnostics["diagnostic_category"] = "slow_inference"
                else:
                    diagnostics["diagnostic_category"] = "provider_success"
            cleanup_git_containment_shim(git_guard_shim_dir)
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.REPAIR_DIAGNOSTICS,
                {**diagnostics, "invocation_kind": invocation_kind},
            )

        stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
        stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
        return (
            subprocess.CompletedProcess(
                args=full_cmd,
                returncode=int(diagnostics.get("return_code") or 0),
                stdout=stdout_text,
                stderr=stderr_text,
            ),
            diagnostics,
        )

    @staticmethod
    def _provider_evidence_partial_snapshot(
        stdout_text: str | None, stderr_text: str | None
    ) -> str | None:
        """Build the legacy bounded snapshot for the separate evidence recorder."""

        text = stdout_text or stderr_text or ""
        if not text:
            return None
        tail = text[-500:]
        tail = re.sub(
            r"(?i)(api[_-]?key|access[_-]?token|secret|password|bearer)\s*[:=]\s*"
            r"['\"]?[^'\"\s,}]+",
            r"\1=<redacted>",
            tail,
        )
        return re.sub(
            r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+",
            "bearer <redacted>",
            tail,
        )

    def _finish_active_planning_provider_evidence(
        self,
        *,
        exception: BaseException | None = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        result: Optional[Dict[str, Any]] = None,
        partial_content_snapshot: str | None = None,
    ) -> Dict[str, Any]:
        recorder = getattr(self, "_active_planning_provider_evidence", None)
        self._active_planning_provider_evidence = None
        if recorder is None:
            return {}
        diagnostics = diagnostics or {}
        if exception is not None:
            return recorder.fail(
                exception,
                response_received=bool(diagnostics.get("provider_response_received")),
                partial_content_snapshot=partial_content_snapshot,
                partial_response_available=bool(
                    diagnostics.get("partial_response_seen")
                ),
            )
        result = result or {}
        result_diagnostics = result.get("runtime_diagnostics") or {}
        if not isinstance(result_diagnostics, dict):
            result_diagnostics = {}
        output = result.get("output")
        response_received = bool(
            result.get("status") == "completed"
            or diagnostics.get("provider_response_received")
        )
        if result.get("status") == "failed":
            failure = OpenClawSessionError(
                str(result.get("error") or "OpenClaw provider returned a failed result")
            )
            return recorder.fail(
                failure,
                response_received=response_received,
                visible_content=output,
                reasoning_content=result.get("reasoning")
                or result_diagnostics.get("reasoning_content"),
                usage=result.get("usage") or result_diagnostics.get("usage"),
                finish_reason=result.get("finish_reason")
                or result_diagnostics.get("finish_reason"),
                provider_request_correlation_id=(
                    result.get("provider_request_correlation_id")
                    or result_diagnostics.get("provider_request_correlation_id")
                ),
                partial_response_available=bool(
                    diagnostics.get("partial_response_seen")
                ),
            )
        return recorder.complete(
            visible_content=output,
            reasoning_content=result.get("reasoning")
            or result_diagnostics.get("reasoning_content"),
            usage=result.get("usage") or result_diagnostics.get("usage"),
            finish_reason=result.get("finish_reason")
            or result_diagnostics.get("finish_reason"),
            provider_request_correlation_id=(
                result.get("provider_request_correlation_id")
                or result_diagnostics.get("provider_request_correlation_id")
            ),
            partial_content_snapshot=partial_content_snapshot,
            partial_response_available=bool(diagnostics.get("partial_response_seen")),
        )

    def parse_cli_response(
        self,
        proc: subprocess.CompletedProcess[str],
        *,
        expected_session_id: str | None = None,
        strict_provider_result: bool = False,
    ) -> Dict[str, Any]:
        """Normalize subprocess output into the same payload shape as streaming execution."""

        return self._parse_openclaw_response(
            proc,
            expected_session_id=expected_session_id,
            strict_provider_result=strict_provider_result,
        )

    def reports_context_overflow(self, result: Optional[Dict[str, Any]]) -> bool:
        """Detect overflow errors for the local OpenClaw CLI/runtime."""

        return self._is_context_overflow_result(result)

    def _resolve_openclaw_command(self) -> List[str]:
        """Resolve the OpenClaw CLI command with fallback locations."""
        configured_args = shlex.split((settings.OPENCLAW_CLI_ARGS or "").strip())
        configured_path = (settings.OPENCLAW_CLI_PATH or "").strip()
        candidates: List[str] = []

        if configured_path:
            candidates.append(configured_path)

        detected_path = shutil.which("openclaw")
        if detected_path:
            candidates.append(detected_path)

        candidates.extend(
            [
                "/usr/local/bin/openclaw",
                "/usr/bin/openclaw",
                str(Path.home() / ".local" / "bin" / "openclaw"),
                "/root/.local/bin/openclaw",
            ]
        )

        for candidate in dict.fromkeys(candidates):
            if (
                candidate
                and os.path.isfile(candidate)
                and os.access(candidate, os.X_OK)
            ):
                return [candidate, *configured_args]

        node_executable = shutil.which("node")
        node_entrypoints = [
            "/opt/openclaw/dist/index.js",
            "/root/.openclaw/app/dist/index.js",
        ]
        for entrypoint in node_entrypoints:
            if node_executable and os.path.isfile(entrypoint):
                return [node_executable, entrypoint, *configured_args]

        raise OpenClawSessionError(
            "OpenClaw CLI not found. Install `openclaw`, add it to PATH, set "
            "`OPENCLAW_CLI_PATH`, or configure `OPENCLAW_CLI_ARGS` for a Node entrypoint."
        )

    def _resolve_openclaw_cli_version(self) -> Optional[str]:
        """Best-effort `openclaw --version` for run-start identity diagnostics.

        Phase 22C-0 (RCA F5.3): the integration works by inference (config
        scraping, stdout scraping) with no versioned contract; recording the
        resolved CLI version at least makes format drift diagnosable after
        the fact instead of invisible. Cached per resolved command for the
        life of the process so this never adds per-task subprocess latency
        beyond the first call (Orchestrator priority: fewer, cheaper calls on
        the execution hot path).
        """

        try:
            base_command = self._resolve_openclaw_command()
        except Exception:
            return None
        cache_key = tuple(base_command)
        if cache_key in _OPENCLAW_VERSION_CACHE:
            return _OPENCLAW_VERSION_CACHE[cache_key]
        try:
            proc = subprocess.run(
                [*base_command, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            output = (proc.stdout or proc.stderr or "").strip()
            version = output.splitlines()[0][:200] if output else None
        except Exception:
            version = None
        _OPENCLAW_VERSION_CACHE[cache_key] = version
        return version

    def _resolve_execution_cwd(self) -> Optional[str]:
        """Resolve the best working directory for OpenClaw subprocess execution."""
        if self.execution_cwd_override:
            return self.execution_cwd_override
        try:
            project_model = None
            if self.project_id is not None:
                project_model = (
                    self.db.query(Project).filter(Project.id == self.project_id).first()
                )
            elif self.session_model and self.session_model.project_id:
                project_model = (
                    self.db.query(Project)
                    .filter(Project.id == self.session_model.project_id)
                    .first()
                )
            elif self.task_model and self.task_model.project_id:
                project_model = (
                    self.db.query(Project)
                    .filter(Project.id == self.task_model.project_id)
                    .first()
                )

            if not project_model:
                return None

            project_workspace = resolve_project_workspace_path(
                project_model.workspace_path, project_model.name
            )

            if self.task_model and should_execute_in_canonical_project_root(
                self.task_model,
                getattr(self.task_model, "execution_profile", None),
                getattr(self.task_model, "title", None),
                getattr(self.task_model, "description", None),
            ):
                return str(project_workspace.resolve())

            if self.task_model and self.task_model.task_subfolder:
                return str(
                    (project_workspace / self.task_model.task_subfolder).resolve()
                )

            return str(project_workspace.resolve())
        except Exception:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                {"diagnostic_category": "execution_failure"},
                level="WARN",
                failure_category="runtime_error",
            )
            return None

    def _resolve_project_root_for_workspace_guard(
        self, *, include_runtime_override: bool = True
    ) -> Optional[str]:
        if include_runtime_override and self.execution_cwd_override:
            # Phase 23C: when execution is redirected into a Task Execution
            # Sandbox, the containment guard (Phase 22C-0) must validate
            # OpenClaw's reported workspaceDir against the Runtime Workspace
            # it was actually dispatched into, not the Project Workspace --
            # otherwise every runtime-workspace execution would trip the
            # guard as a false positive. The guard itself stays fully active.
            return self.execution_cwd_override
        try:
            project_model = None
            if self.project_id is not None:
                project_model = (
                    self.db.query(Project).filter(Project.id == self.project_id).first()
                )
            elif self.session_model and self.session_model.project_id:
                project_model = (
                    self.db.query(Project)
                    .filter(Project.id == self.session_model.project_id)
                    .first()
                )
            elif self.task_model and self.task_model.project_id:
                project_model = (
                    self.db.query(Project)
                    .filter(Project.id == self.task_model.project_id)
                    .first()
                )
            if not project_model:
                return None
            return str(
                resolve_project_workspace_path(
                    project_model.workspace_path, project_model.name
                ).resolve()
            )
        except Exception:
            return None

    def _append_runtime_event(
        self, event_type: str, details: Optional[Dict[str, Any]] = None
    ) -> None:
        """Best-effort typed runtime event append for local OpenClaw flows."""

        if not self.task_model:
            return

        project_dir = self._resolve_execution_cwd()
        if not project_dir:
            return
        if (
            self.task_model
            and not should_execute_in_canonical_project_root(
                self.task_model,
                getattr(self.task_model, "execution_profile", None),
                getattr(self.task_model, "title", None),
                getattr(self.task_model, "description", None),
            )
            and getattr(self.task_model, "task_subfolder", None)
        ):
            project_dir = str(
                (Path(project_dir) / str(self.task_model.task_subfolder)).resolve()
            )

        try:
            append_orchestration_event(
                project_dir=project_dir,
                session_id=self.session_id,
                task_id=self.task_model.id,
                event_type=event_type,
                details=details or {},
            )
        except Exception:
            pass

    @staticmethod
    def _should_emit_stderr_line(line_text: str) -> bool:
        """Hide raw OpenClaw JSON telemetry from live logs while keeping it in buffers."""

        trimmed = (line_text or "").strip()
        if not trimmed:
            return False

        if (
            '"propertiesCount"' in trimmed
            or '"schemaChars"' in trimmed
            or '"summaryChars"' in trimmed
            or '"promptChars"' in trimmed
            or '"blockChars"' in trimmed
            or '"rawChars"' in trimmed
            or '"injectedChars"' in trimmed
            or '"bootstrapTotalMaxChars"' in trimmed
            or '"bootstrapTruncation"' in trimmed
            or '"systemPromptReport"' in trimmed
            or '"injectedWorkspaceFiles"' in trimmed
            or '"payloads"' in trimmed
            or '"mediaUrl"' in trimmed
            or '"agentMeta"' in trimmed
            or '"durationMs"' in trimmed
            or '"lastCallUsage"' in trimmed
            or '"cacheRead"' in trimmed
            or '"cacheWrite"' in trimmed
            or '"listChars"' in trimmed
            or '"tools"' in trimmed
            or '"replayInvalid"' in trimmed
            or '"livenessState"' in trimmed
            or '"stopReason"' in trimmed
        ):
            return False

        return not any(
            pattern.match(trimmed) for pattern in _NOISY_OPENCLAW_STDERR_PATTERNS
        )

    async def create_session(
        self, task_description: str, context: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Create a new OpenClaw session for task execution

        Args:
            task_description: Description of the task to execute
            context: Additional context (previous logs, project info, etc.)

        Returns:
            OpenClaw session key

        Raises:
            OpenClawSessionError: If session creation fails
        """
        try:
            # Session lifecycle diagnostics are optional and carry no prompt text.
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.SESSION_START,
                {
                    "diagnostic_category": "inference_progress",
                    "runtime_status": "not_started",
                },
            )

            # Use the main OpenClaw session that already exists
            self.openclaw_session_key = "agent:main:main"

            # Generate a stable session ID for this task run; all steps share it
            # so the AI agent retains context across the entire task lifecycle.
            task_id_str = str(self.task_id or self.session_id)
            self._task_session_id = (
                f"orchestrator-task-{task_id_str}-{int(time.time())}"
            )

            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.SESSION_READY,
                {
                    "diagnostic_category": "inference_progress",
                    "runtime_status": "running",
                },
            )

            return self.openclaw_session_key

        except Exception as e:
            error_msg = f"Failed to create OpenClaw session: {str(e)}"
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                {
                    "diagnostic_category": "execution_failure",
                    "runtime_status": "failed",
                },
                level="ERROR",
                failure_category="runtime_error",
            )
            raise OpenClawSessionError(error_msg)

    async def create_openclaw_session(
        self, task_description: str, context: Optional[Dict[str, Any]] = None
    ) -> str:
        """Backward-compatible alias for older callers."""

        return await self.create_session(task_description, context=context)

    async def execute_task(
        self,
        prompt: str,
        timeout_seconds: int = 300,
        log_callback: Optional[Callable[..., None]] = None,
        *,
        reuse_task_session: bool = True,
        diagnostic_label: Optional[str] = None,
        diagnostic_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Execute a task via OpenClaw session (legacy single-mode)

        OPTIMIZATIONS:
        - Optimize prompt to reduce planning time
        - Compress context to reduce token usage
        - Track performance metrics

        Args:
            prompt: The prompt/task to execute
            timeout_seconds: Maximum execution time
            log_callback: Optional callback for real-time log streaming

        Returns:
            Execution result with logs and status

        Raises:
            OpenClawSessionError: If execution fails
        """
        self._require_supported_enforcement_route()
        with start_langfuse_observation(
            name="openclaw-agent-request",
            as_type="generation",
            input=build_text_trace_payload(prompt),
            metadata={
                "backend": self.backend_descriptor.name,
                "session_id": self.session_id,
                "task_id": self.task_id,
                "reuse_task_session": reuse_task_session,
                "demo_mode": self.use_demo_mode,
            },
            model=self._model_family_for_role(),
        ) as observation:
            try:
                # OPTIMIZATION: Track start time
                perf_tracker.start("execute_task")
                start_time = time.time()

                # OPTIMIZATION: Optimize prompt to reduce planning time
                optimized_prompt = optimize_prompt(prompt, max_tokens=25000)

                # Check if we should use demo mode or real execution
                if self.use_demo_mode:
                    # DEMO MODE: Return mock logs (for UI testing)
                    result = await self._execute_demo_mode(optimized_prompt)
                    # Demo mode always completes successfully (by design)
                    result["status"] = "completed"
                else:
                    # REAL MODE: Execute task via OpenClaw HTTP API
                    diagnostics_kwargs: Dict[str, Any] = {}
                    if diagnostic_label:
                        diagnostics_kwargs = {
                            "diagnostic_label": diagnostic_label,
                            "diagnostic_metadata": {
                                **(diagnostic_metadata or {}),
                                "original_prompt_size": len(prompt or ""),
                                "optimized_prompt_size": len(optimized_prompt or ""),
                                "optimizer_applied": optimized_prompt != prompt,
                                "optimizer_target_chars": 75000,
                            },
                        }
                    result = await self.execute_task_with_streaming(
                        optimized_prompt,
                        timeout_seconds,
                        log_callback,
                        reuse_task_session=reuse_task_session,
                        **diagnostics_kwargs,
                    )
                    if self._is_context_overflow_result(result):
                        retry_prompt = optimize_prompt(
                            prompt,
                            max_tokens=700,
                            hard_char_limit=1800,
                        )
                        if retry_prompt != optimized_prompt:
                            retry_diagnostics_kwargs: Dict[str, Any] = {}
                            if diagnostic_label:
                                retry_diagnostics_kwargs = {
                                    "diagnostic_label": diagnostic_label,
                                    "diagnostic_metadata": {
                                        **(diagnostic_metadata or {}),
                                        "original_prompt_size": len(prompt or ""),
                                        "optimized_prompt_size": len(
                                            retry_prompt or ""
                                        ),
                                        "optimizer_applied": retry_prompt != prompt,
                                        "optimizer_target_chars": 1800,
                                        "context_overflow_retry": True,
                                    },
                                }
                            self._log_openclaw_diagnostic(
                                OpenClawDiagnosticEvent.EXECUTION_RETRY,
                                {
                                    "diagnostic_category": "provider_failure",
                                    "retry_attempt": 1,
                                },
                                level="WARN",
                            )
                            result = await self.execute_task_with_streaming(
                                retry_prompt,
                                timeout_seconds,
                                log_callback,
                                reuse_task_session=reuse_task_session,
                                **retry_diagnostics_kwargs,
                            )

                # OPTIMIZATION: Log performance metrics
                duration = time.time() - start_time
                self._log_openclaw_diagnostic(
                    OpenClawDiagnosticEvent.PROCESS_RESULT,
                    {
                        "duration_seconds": duration,
                        "runtime_status": result.get("status"),
                    },
                )

                result_status = result.get("status")
                if result_status == "completed":
                    self._log_openclaw_diagnostic(
                        OpenClawDiagnosticEvent.PROCESS_RESULT,
                        {
                            "diagnostic_category": "provider_success",
                            "runtime_status": "completed",
                        },
                    )
                elif result_status == "failed":
                    self._log_openclaw_diagnostic(
                        OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                        {
                            "diagnostic_category": "execution_failure",
                            "runtime_status": "failed",
                        },
                        level="ERROR",
                        failure_category="runtime_error",
                    )
                else:
                    self._log_openclaw_diagnostic(
                        OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                        {"runtime_status": "unknown"},
                        level="WARNING",
                    )

                result.setdefault("backend", self.backend_descriptor.name)
                result.setdefault("model_family", self._model_family_for_role())
                result.setdefault(
                    "backend_capabilities",
                    self.backend_descriptor.capabilities.to_dict(),
                )
                update_langfuse_observation(
                    observation,
                    output=build_text_trace_payload(
                        result.get("output") or result.get("error") or result_status
                    ),
                    metadata={
                        "status": result_status,
                        "backend": self.backend_descriptor.name,
                    },
                    level="ERROR" if result_status == "failed" else None,
                    status_message=(
                        str(result.get("error") or "")[:500]
                        if result_status == "failed"
                        else None
                    ),
                )
                return result

            except Exception as e:
                error_msg = f"Task execution failed: {str(e)}"
                self._log_openclaw_diagnostic(
                    OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                    {
                        "diagnostic_category": "execution_failure",
                        "runtime_status": "failed",
                    },
                    level="ERROR",
                    failure_category="runtime_error",
                )
                update_langfuse_observation(
                    observation,
                    level="ERROR",
                    status_message=error_msg[:500],
                    output={"status": "failed", "reason": "exception"},
                )

                wrapped_error = OpenClawSessionError(error_msg)
                diagnostics = getattr(e, "runtime_diagnostics", None)
                if isinstance(diagnostics, dict):
                    wrapped_error.runtime_diagnostics = diagnostics
                raise wrapped_error

    @staticmethod
    def _is_context_overflow_result(result: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(result, dict):
            return False

        candidates = [
            str(result.get("error") or ""),
            str(result.get("output") or ""),
        ]
        lowered = "\n".join(candidates).lower()
        markers = (
            "context window exceeded",
            "context size has been exceeded",
            "context length exceeded",
            "prompt is too long for the model",
        )
        return any(marker in lowered for marker in markers)

    async def _check_and_request_permission(
        self,
        operation_type: str,
        target_path: Optional[str] = None,
        command: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        """
        Check if permission is required and request if needed

        Args:
            operation_type: Type of operation
            target_path: Target path
            command: Shell command
            description: User-friendly description

        Returns:
            True if permission granted or not required
        """
        if not self.session_model or not self.session_model.project_id:
            return True  # No project context, skip permission check

        try:
            permission_service = PermissionApprovalService(self.db)

            # Check if permission is required
            if not permission_service.check_permission_required(
                operation_type, target_path
            ):
                self._log_entry(
                    "INFO", f"Permission not required for: {operation_type}"
                )
                return True

            # Check if already granted
            if permission_service.is_permission_granted(
                self.session_model.project_id,
                operation_type,
                target_path or "",
                self.session_model.id,
            ):
                self._log_entry(
                    "INFO", f"Permission already granted for: {operation_type}"
                )
                return True

            # Request permission
            self._log_entry(
                "WARN",
                f"Permission required for: {operation_type} on {target_path or command}",
            )

            permission = permission_service.create_permission_request(
                project_id=self.session_model.project_id,
                session_id=self.session_model.id,
                task_id=self.task_model.id if self.task_model else None,
                operation_type=operation_type,
                target_path=target_path,
                command=command,
                description=description,
                expires_in_minutes=30,
            )

            self._log_entry(
                "INFO",
                f"Permission request created: {permission.id}, waiting for approval",
            )
            self._append_runtime_event(
                EventType.WAITING_FOR_INPUT,
                {
                    "kind": "permission_request",
                    "permission_request_id": permission.id,
                    "operation_type": operation_type,
                    "target_path": target_path,
                    "command": command,
                    "description": description,
                },
            )

            # Return False to indicate permission is pending
            return False

        except (ValueError, TypeError, AttributeError) as e:
            self._log_entry(
                "ERROR",
                f"Permission check failed and operation was allowed: {str(e)}",
            )
            # Fail open - allow operation if permission system fails
            return True

    async def _execute_demo_mode(self, prompt: str) -> Dict[str, Any]:
        """
        Demo mode: Return mock logs for UI testing

        Args:
            prompt: Task prompt

        Returns:
            Mock execution result
        """
        # Get recent logs from database
        recent_logs = (
            self.db.query(LogEntry)
            .filter(LogEntry.session_id == self.session_id)
            .order_by(LogEntry.created_at.desc())
            .limit(10)
            .all()
        )

        self._log_entry("INFO", "Running in DEMO MODE - no actual task execution")

        return {
            "status": "completed",
            "mode": "demo",
            "output": f"Demo execution of: {prompt[:50]}...",
            "logs": [
                {
                    "level": log.level,
                    "message": log.message,
                    "timestamp": log.created_at.isoformat(),
                }
                for log in recent_logs
            ],
            "execution_time": 0.0,
            "note": "Demo mode - no actual task was executed. Enable real mode to execute via OpenClaw API.",
        }

    async def stream_logs(self, callback: callable) -> None:
        """
        Stream logs from OpenClaw session to callback

        Args:
            callback: Function to receive log entries (log_level, message, metadata)
        """
        try:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.LOG_STREAM_START,
                {
                    "diagnostic_category": "inference_progress",
                    "runtime_status": "running",
                },
            )

            # TODO: Implement actual log streaming
            # This would read from OpenClaw session logs and emit via callback

            while True:
                # Simulate log stream
                await callback(
                    "INFO", "Log stream active...", {"session_id": self.session_id}
                )
                # Break for now (would be infinite loop in production)
                break

        except Exception:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                {
                    "diagnostic_category": "execution_failure",
                    "runtime_status": "failed",
                },
                level="ERROR",
                failure_category="runtime_error",
            )
            raise

    async def execute_task_with_streaming(
        self,
        prompt: str,
        timeout_seconds: int = 300,
        log_callback: Optional[Callable] = None,
        *,
        reuse_task_session: bool = True,
        diagnostic_label: Optional[str] = None,
        diagnostic_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute task via OpenClaw CLI with real-time log streaming (optimized)"""
        self._require_supported_enforcement_route()
        self._require_protected_provider_execution()
        capture_evaluator_response = diagnostic_label == "EVALUATOR_RESPONSE_EVIDENCE"

        # Reuse the stable per-task session ID set in create_openclaw_session so
        # all steps in this task share one AI context window.
        task_id_str = str(self.task_id or self.session_id)
        if reuse_task_session:
            new_session_id = (
                self._task_session_id
                or f"orchestrator-task-{task_id_str}-{int(time.time())}"
            )
        else:
            new_session_id = (
                f"orchestrator-task-{task_id_str}-fresh-{int(time.time() * 1000)}"
            )

        git_guard_shim_dir = None
        try:
            openclaw_command = self._resolve_openclaw_command()
            execution_cwd = self._resolve_execution_cwd()
            full_cmd = self._build_openclaw_agent_command(
                openclaw_command, cwd=execution_cwd
            )
            self._apply_discovery_tool_suppression(diagnostic_label)
            self._validate_runtime_invocation_boundary(execution_cwd)

            # Phase 22C-0 containment setup: resolve the identity this run is
            # accountable to, snapshot the project root for pollution
            # detection, and install the git-mutation-blocking PATH shim.
            # All best-effort / non-fatal -- a containment-setup problem must
            # not itself block a task that would otherwise dispatch fine.
            runtime_workspace_for_pollution = execution_cwd
            runtime_root = self._resolve_project_root_for_workspace_guard()
            canonical_project_root = self._resolve_project_root_for_workspace_guard(
                include_runtime_override=False
            )
            expected_project_root = runtime_root or execution_cwd
            canonical_project_root = canonical_project_root or expected_project_root
            if canonical_project_root == runtime_workspace_for_pollution:
                runtime_workspace_for_pollution = None
            pre_execution_canonical_top_level: set | Dict[str, Dict[str, Any]] = {}
            pre_execution_runtime_top_level: set | Dict[str, Dict[str, Any]] | None = (
                None
            )
            if canonical_project_root:
                pre_execution_canonical_top_level = snapshot_workspace_entry_evidence(
                    Path(canonical_project_root)
                )
            if runtime_workspace_for_pollution:
                pre_execution_runtime_top_level = snapshot_workspace_entry_evidence(
                    Path(runtime_workspace_for_pollution)
                )
            expected_project_root = (
                self._resolve_project_root_for_workspace_guard() or execution_cwd
            )
            execution_started_at_epoch = time.time()
            subprocess_env, git_guard_shim_dir = build_git_containment_env()
            subprocess_env = self._apply_workspace_binding_env(subprocess_env)
            openclaw_version = self._resolve_openclaw_cli_version()

            full_cmd.extend(
                [
                    "--local",
                    "--session-id",
                    new_session_id,
                    "--message",
                    prompt,
                    "--json",
                    "--timeout",
                    str(timeout_seconds),
                ]
            )
            started_at = time.monotonic()
            first_output_at: Optional[float] = None
            last_output_at: Optional[float] = None
            previous_output_at: Optional[float] = None
            max_silent_gap: Optional[float] = None
            return_code: Optional[int] = None
            timed_out = False
            cancelled = False
            timeout_boundary: Optional[str] = None
            process: Optional[asyncio.subprocess.Process] = None
            process_pid: Optional[int] = None
            subprocess_start_seconds: Optional[float] = None
            subprocess_started_after_seconds: Optional[float] = None
            activity_state = "startup_wait"
            partial_response_seen = False
            cleanup_status = "not_started"
            stream_diagnostics: Dict[str, Any] = {}
            stream_captures = (
                {
                    "stdout": _CapturedStreamDigest(),
                    "stderr": _CapturedStreamDigest(),
                }
                if capture_evaluator_response
                else None
            )

            stdout_chunks: List[str] = []
            stderr_chunks: List[str] = []
            cli_lock_diagnostics: Dict[str, Any] = {}
            invocation_kind = self._diagnostic_invocation_kind(diagnostic_label)

            async def stream_output(
                stream,
                level: str,
                chunks: List[str],
                stream_name: str,
                emit_live_logs: bool = True,
            ) -> None:
                nonlocal first_output_at, last_output_at
                nonlocal previous_output_at, max_silent_gap
                nonlocal activity_state, partial_response_seen
                while True:
                    line = await stream.readline()
                    if not line:
                        break

                    _capture_evaluator_stream_chunk(stream_captures, stream_name, line)

                    now = time.monotonic()
                    if first_output_at is None:
                        first_output_at = now
                    if previous_output_at is not None:
                        gap = now - previous_output_at
                        max_silent_gap = (
                            gap if max_silent_gap is None else max(max_silent_gap, gap)
                        )
                    previous_output_at = now
                    last_output_at = now

                    line_text = line.decode("utf-8", errors="replace").strip()
                    chunks.append(line_text)
                    partial_response_seen = self._partial_model_content_seen(
                        "\n".join(filter(None, stdout_chunks)).strip(),
                        "\n".join(filter(None, stderr_chunks)).strip(),
                    )
                    activity_state = (
                        "partial_response_wait"
                        if partial_response_seen
                        else "active_output"
                    )

                    if line_text:
                        if emit_live_logs:
                            if level == "WARN" and not self._should_emit_stderr_line(
                                line_text
                            ):
                                continue
                            # Commit each streamed line so the session websocket,
                            # which polls the database, can surface a safe event
                            # immediately without retaining provider content.
                            self._log_openclaw_diagnostic(
                                OpenClawDiagnosticEvent.OUTPUT_CHUNK,
                                {
                                    "stream_channel": stream_name,
                                    "stream_byte_count": len(line),
                                    "stream_sha256": hashlib.sha256(line).hexdigest(),
                                    "response_present": partial_response_seen,
                                },
                                level=level,
                            )

                            if log_callback:
                                await log_callback(level, line_text)

            try:
                max_lock_retry_attempts = max(1, OPENCLAW_CLI_LOCK_RETRY_ATTEMPTS)
                for cli_attempt in range(1, max_lock_retry_attempts + 1):
                    process = None
                    stdout_chunks.clear()
                    stderr_chunks.clear()
                    return_code = None
                    subprocess_start_started_at = time.monotonic()
                    process = await asyncio.create_subprocess_exec(
                        *full_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=self.STREAM_READ_LIMIT,
                        cwd=execution_cwd,
                        env=subprocess_env,
                        start_new_session=True,
                        **self._workspace_binding_spawn_kwargs(),
                    )
                    register_process_group(process.pid)
                    subprocess_started_at = time.monotonic()
                    process_pid = process.pid
                    subprocess_start_seconds = (
                        subprocess_started_at - subprocess_start_started_at
                    )
                    subprocess_started_after_seconds = (
                        subprocess_started_at - started_at
                    )

                    await asyncio.wait_for(
                        asyncio.gather(
                            # OpenClaw emits its final machine-readable JSON on stdout.
                            # Buffer it for parsing, but don't flood Live Logs with raw JSON lines.
                            stream_output(
                                process.stdout,
                                "INFO",
                                stdout_chunks,
                                "stdout",
                                emit_live_logs=False,
                            ),
                            # Keep stderr visible because it contains actionable warnings/errors.
                            stream_output(
                                process.stderr,
                                "WARN",
                                stderr_chunks,
                                "stderr",
                                emit_live_logs=True,
                            ),
                        ),
                        timeout=timeout_seconds + 30,
                    )

                    return_code = await asyncio.wait_for(
                        process.wait(), timeout=timeout_seconds + 30
                    )
                    cleanup_status = "completed"
                    unregister_process_group(process.pid)
                    stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
                    stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
                    if (
                        return_code != 0
                        and cli_attempt < max_lock_retry_attempts
                        and self._is_openclaw_cli_lock_contention(
                            stdout_text, stderr_text
                        )
                    ):
                        retry_delay = min(
                            10.0, OPENCLAW_CLI_LOCK_RETRY_BASE_SECONDS * cli_attempt
                        )
                        cli_lock_diagnostics = {
                            "openclaw_cli_lock_retry_attempt": cli_attempt,
                            "openclaw_cli_lock_retry_attempts": cli_attempt,
                            "openclaw_cli_lock_retry_max_attempts": (
                                max_lock_retry_attempts
                            ),
                            "openclaw_cli_lock_retry_delay_seconds": round(
                                retry_delay, 3
                            ),
                        }
                        self._log_openclaw_diagnostic(
                            OpenClawDiagnosticEvent.CLI_RETRY,
                            {
                                "diagnostic_category": "inference_progress",
                                "retry_attempt": cli_attempt,
                                "retry_max_attempts": max_lock_retry_attempts,
                                "retry_delay_seconds": retry_delay,
                            },
                            level="WARN",
                        )
                        await asyncio.sleep(retry_delay)
                        continue
                    if cli_attempt > 1:
                        cli_lock_diagnostics = {
                            **cli_lock_diagnostics,
                            "openclaw_cli_lock_retry_attempts": cli_attempt - 1,
                        }
                    break
            except asyncio.TimeoutError:
                timed_out = True
                timeout_boundary = self._diagnostic_timeout_boundary(diagnostic_label)
                try:
                    if process is not None:
                        await self._terminate_process_with_bounded_reap(
                            process, stream_diagnostics
                        )
                        return_code = process.returncode
                        cleanup_status = stream_diagnostics.get(
                            "cleanup_status", "completed"
                        )
                except Exception:
                    logger.debug(
                        "[OPENCLAW] Failed to terminate timed out process cleanly"
                    )
                stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
                stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
                timeout_error = OpenClawSessionError(
                    f"Task timed out after {timeout_seconds}s"
                )
                stream_diagnostics.update(
                    {
                        **(diagnostic_metadata or {}),
                        "diagnostic_label": diagnostic_label,
                        "diagnostic_label_architecture": (
                            self._diagnostic_label_architecture(diagnostic_label)
                        ),
                        "timeout_seconds": timeout_seconds,
                        "timeout_with_cleanup_seconds": timeout_seconds + 30,
                        "duration_seconds": round(time.monotonic() - started_at, 3),
                        "stdout_chars": len(stdout_text),
                        "stderr_chars": len(stderr_text),
                        "stdout_lines": len([line for line in stdout_chunks if line]),
                        "stderr_lines": len([line for line in stderr_chunks if line]),
                        **self._channel_metadata(stdout_text, stderr_text),
                        **cli_lock_diagnostics,
                        "timed_out": True,
                        "cancelled": False,
                        "return_code": return_code,
                        "process_pid": process_pid,
                        "subprocess_start_seconds": (
                            None
                            if subprocess_start_seconds is None
                            else round(subprocess_start_seconds, 3)
                        ),
                        "subprocess_started_after_seconds": (
                            None
                            if subprocess_started_after_seconds is None
                            else round(subprocess_started_after_seconds, 3)
                        ),
                        "timeout_boundary": timeout_boundary,
                    }
                )
                timeout_error.runtime_diagnostics = stream_diagnostics
                timeout_error.provider_evidence_partial_snapshot = (
                    self._provider_evidence_partial_snapshot(stdout_text, stderr_text)
                )
                raise timeout_error
            except asyncio.CancelledError as exc:
                cancelled = True
                timeout_boundary = "caller_cancelled"
                try:
                    if process is not None:
                        await self._terminate_process_with_bounded_reap(
                            process, stream_diagnostics
                        )
                        return_code = process.returncode
                        cleanup_status = stream_diagnostics.get(
                            "cleanup_status", "completed"
                        )
                except Exception:
                    logger.debug(
                        "[OPENCLAW] Failed to terminate cancelled process cleanly"
                    )
                exc.runtime_diagnostics = stream_diagnostics
                exc.provider_evidence_partial_snapshot = (
                    self._provider_evidence_partial_snapshot(
                        "\n".join(filter(None, stdout_chunks)).strip(),
                        "\n".join(filter(None, stderr_chunks)).strip(),
                    )
                )
                raise
            except Exception as exc:
                # Any other failure (e.g. an oversized stream line) must still
                # terminate the live child rather than abandon it.
                if process is not None and process.returncode is None:
                    try:
                        await self._terminate_process_with_bounded_reap(
                            process, stream_diagnostics
                        )
                    except Exception:
                        # Preserve a useful failure signal without persisting
                        # the cleanup exception text or any stream content.
                        self._log_openclaw_diagnostic(
                            OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                            {
                                "diagnostic_category": "execution_failure",
                                "runtime_status": "failed",
                            },
                            level="ERROR",
                            failure_category="runtime_error",
                        )
                        raise
                    return_code = process.returncode
                    cleanup_status = stream_diagnostics.get(
                        "cleanup_status", "completed"
                    )
                exc.provider_evidence_partial_snapshot = (
                    self._provider_evidence_partial_snapshot(
                        "\n".join(filter(None, stdout_chunks)).strip(),
                        "\n".join(filter(None, stderr_chunks)).strip(),
                    )
                )
                raise
            finally:
                stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
                stderr_text = "\n".join(filter(None, stderr_chunks)).strip()
                duration_seconds = time.monotonic() - started_at
                truncated = "truncated" in (f"{stdout_text}\n{stderr_text}".lower())
                channel_metadata = self._channel_metadata(stdout_text, stderr_text)
                partial_response_seen = self._partial_model_content_seen(
                    stdout_text, stderr_text
                )
                response_ready = bool(return_code == 0 and partial_response_seen)
                activity_classification = self._classify_activity(
                    timed_out=timed_out,
                    cancelled=cancelled,
                    timeout_boundary=timeout_boundary,
                    no_output_timeout=False,
                    output_started=first_output_at is not None,
                    response_ready=response_ready,
                    partial_response_seen=partial_response_seen,
                    return_code=return_code,
                )
                activity_state = self._activity_state_for_classification(
                    activity_classification,
                    output_started=first_output_at is not None,
                )
                output_channel = channel_metadata.get("output_channel_used") or "none"
                if output_channel == "none" and partial_response_seen:
                    output_channel = "stderr" if stderr_text else "stdout"
                stream_diagnostics.update(
                    {
                        **(diagnostic_metadata or {}),
                        "diagnostic_label": diagnostic_label,
                        "diagnostic_label_architecture": (
                            self._diagnostic_label_architecture(diagnostic_label)
                        ),
                        "timeout_seconds": timeout_seconds,
                        "timeout_with_cleanup_seconds": timeout_seconds + 30,
                        "planning_prompt_size": len(prompt or ""),
                        "planning_duration": round(duration_seconds, 3),
                        "duration_seconds": round(duration_seconds, 3),
                        "first_output_after_seconds": (
                            None
                            if first_output_at is None
                            else round(first_output_at - started_at, 3)
                        ),
                        "last_output_after_seconds": (
                            None
                            if last_output_at is None
                            else round(last_output_at - started_at, 3)
                        ),
                        "max_silent_gap_seconds": (
                            None if max_silent_gap is None else round(max_silent_gap, 3)
                        ),
                        "first_output_delay_seconds": (
                            None
                            if first_output_at is None
                            else round(first_output_at - started_at, 3)
                        ),
                        "stdout_chars": len(stdout_text),
                        "stderr_chars": len(stderr_text),
                        "stdout_lines": len([line for line in stdout_chunks if line]),
                        "stderr_lines": len([line for line in stderr_chunks if line]),
                        **channel_metadata,
                        **cli_lock_diagnostics,
                        "output_token_estimate": self._estimate_token_count(
                            f"{stdout_text}\n{stderr_text}".strip()
                        ),
                        "stream_stalled": activity_classification
                        == "partial_stream_stall",
                        "activity_state": activity_state,
                        "activity_classification": activity_classification,
                        "terminal_reason": activity_classification,
                        "partial_response_seen": partial_response_seen,
                        "response_channel": output_channel,
                        "cleanup_status": cleanup_status or "completed",
                        "truncated": truncated,
                        "truncated_output_detected": truncated,
                        "timed_out": timed_out,
                        "cancelled": cancelled,
                        "return_code": return_code,
                        "process_pid": process_pid,
                        "subprocess_start_seconds": (
                            None
                            if subprocess_start_seconds is None
                            else round(subprocess_start_seconds, 3)
                        ),
                        "subprocess_started_after_seconds": (
                            None
                            if subprocess_started_after_seconds is None
                            else round(subprocess_started_after_seconds, 3)
                        ),
                        "timeout_boundary": timeout_boundary,
                        "contract_violation_type": None,
                        **self._provider_bound_prompt_metadata(
                            prompt, invocation_kind=invocation_kind
                        ),
                        "provider_invocation_started": process_pid is not None,
                        "provider_response_received": response_ready,
                        "invocation": self._openclaw_invocation_metadata(
                            full_cmd=full_cmd,
                            prompt=prompt,
                            timeout_seconds=timeout_seconds,
                            cwd=execution_cwd,
                            invocation_kind=invocation_kind,
                            isolate_workspace_context=False,
                            no_output_timeout_seconds=None,
                            expected_project_root=expected_project_root,
                            openclaw_version=openclaw_version,
                            git_containment_active=git_guard_shim_dir is not None,
                        ),
                        **_captured_evaluator_stream_metadata(stream_captures),
                    }
                )
                if activity_classification == "caller_cancelled":
                    stream_diagnostics["diagnostic_category"] = "caller_cancelled"
                if diagnostic_label:
                    self._log_openclaw_diagnostic(
                        event_for_diagnostic_label(diagnostic_label),
                        stream_diagnostics,
                    )
            stdout_text = "\n".join(filter(None, stdout_chunks)).strip()
            stderr_text = "\n".join(filter(None, stderr_chunks)).strip()

            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.PROCESS_RESULT,
                {
                    **stream_diagnostics,
                    "return_code": return_code,
                    "stdout_chars": len(stdout_text),
                    "stderr_chars": len(stderr_text),
                },
            )

            completed = subprocess.CompletedProcess(
                args=full_cmd,
                returncode=return_code,
                stdout=stdout_text,
                stderr=stderr_text,
            )
            # Keep this import below the retained Phase32 source span so
            # historical byte-offset evidence remains reconstructible.
            from app.services.orchestration.planning.discovery_contract_capture import (
                DiscoveryContractCapture,
            )

            capture = DiscoveryContractCapture.from_metadata(diagnostic_metadata)
            if capture is not None:
                capture.record_openclaw_cli_response(
                    stdout=stdout_text,
                    stderr=stderr_text,
                    return_code=return_code,
                )
            result = self._parse_openclaw_response(
                completed,
                capture_response_diagnostics=capture_evaluator_response,
            )
            if capture is not None:
                capture.record_runtime_output(result.get("output"))
            if stream_diagnostics:
                response_diagnostics = result.pop("response_diagnostics", None)
                result["runtime_diagnostics"] = {
                    **stream_diagnostics,
                    **dict(result.pop("provider_result_diagnostics", {}) or {}),
                }
                if capture_evaluator_response and isinstance(
                    response_diagnostics, dict
                ):
                    result["runtime_diagnostics"][
                        "response_diagnostics"
                    ] = response_diagnostics
            result["openclaw_version"] = openclaw_version
            result["selected_openclaw_agent"] = self._last_selected_openclaw_agent_id
            result["runtime_result"] = {
                **self._runtime_result_contract(),
                "openclaw_version": openclaw_version,
                "selected_openclaw_agent": self._last_selected_openclaw_agent_id,
            }
            self._record_runtime_pollution(
                result,
                expected_project_root=canonical_project_root,
                pre_execution_top_level=pre_execution_canonical_top_level,
                runtime_workspace=runtime_workspace_for_pollution,
                runtime_pre_execution_top_level=pre_execution_runtime_top_level,
            )
            return self._apply_reported_workspace_guard(
                result,
                reported_workspace_dir=self._extract_reported_workspace_dir(
                    stdout_text, stderr_text
                ),
                expected_project_root=expected_project_root,
                execution_started_at_epoch=execution_started_at_epoch,
            )

        except asyncio.TimeoutError:
            try:
                if process is not None:
                    await self._terminate_process_with_bounded_reap(
                        process, stream_diagnostics
                    )
            except Exception:
                logger.debug("[OPENCLAW] Failed to terminate timed out process cleanly")

            raise OpenClawSessionError(f"Task timed out after {timeout_seconds}s")

        except Exception:
            self._log_openclaw_diagnostic(
                OpenClawDiagnosticEvent.EXECUTION_FAILURE,
                {
                    "diagnostic_category": "execution_failure",
                    "runtime_status": "failed",
                },
                level="ERROR",
                failure_category="runtime_error",
            )
            raise
        finally:
            cleanup_git_containment_shim(git_guard_shim_dir)

    async def track_tool_execution(
        self, tool_name: str, params: Dict[str, Any], result: Any, success: bool
    ) -> None:
        """
        Track tool execution for audit trail

        Args:
            tool_name: Name of the tool executed
            params: Tool parameters
            result: Tool execution result
            success: Whether execution was successful
        """
        try:
            tool_log = {
                "tool": tool_name,
                "params": params,
                "result": str(result)[:1000],  # Truncate long results
                "success": success,
                "timestamp": datetime.now(UTC).isoformat(),
                "session_id": self.session_id,
                "task_id": self.task_id,
            }

            level = "INFO" if success else "ERROR"
            message = (
                f"Tool '{tool_name}' executed {'successfully' if success else 'failed'}"
            )

            self._log_entry(level, message, metadata=json.dumps(tool_log))

        except Exception as e:
            logger.error(f"Failed to track tool execution: {str(e)}")

    async def get_session_context(self) -> Dict[str, Any]:
        """
        Get current session context for LLM prompts

        Returns:
            Dictionary with session state, recent logs, task info
        """
        # Get recent log entries
        recent_logs = (
            self.db.query(LogEntry)
            .filter(LogEntry.session_id == self.session_id)
            .order_by(LogEntry.created_at.desc())
            .limit(20)
            .all()
        )

        logs_data = [
            {
                "level": log.level,
                "message": log.message,
                "timestamp": log.created_at.isoformat(),
                "metadata": json.loads(log.log_metadata) if log.log_metadata else {},
            }
            for log in recent_logs
        ]

        # Get task context if available
        task_context = None
        if self.task_model:
            task_context = {
                "id": self.task_model.id,
                "title": self.task_model.title,
                "status": self.task_model.status.value,
                "description": self.task_model.description,
                "steps": (
                    json.loads(self.task_model.steps) if self.task_model.steps else None
                ),
                "current_step": self.task_model.current_step,
            }

        return {
            "session_id": self.session_id,
            "session_name": (
                self.session_model.name
                if self.session_model
                else (
                    self.task_model.project.name
                    if self.task_model and self.task_model.project
                    else "Unknown"
                )
            ),
            "task": task_context,
            "recent_logs": logs_data,
            "openclaw_session_key": self.openclaw_session_key,
            "project_workspace_path": (
                # Phase 23D-1: when execution is redirected into a Task
                # Execution Sandbox, verify_workspace_contract's pre-execution
                # check compares this field against the sandboxed
                # expected_root; reuse the same Phase 23C override the
                # post-execution guard already honors so both checks agree
                # on which root is authoritative for this dispatch.
                self.execution_cwd_override
                or (
                    str(
                        resolve_project_workspace_path(
                            self.task_model.project.workspace_path,
                            self.task_model.project.name,
                        ).resolve()
                    )
                    if self.task_model
                    and self.task_model.project
                    and self.task_model.project.workspace_path
                    else None
                )
            ),
            "task_workspace_path": self._resolve_execution_cwd(),
            "execution_cwd": self._resolve_execution_cwd(),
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
    ) -> Dict[str, Any]:
        """Run a one-shot prompt using the CLI request path."""
        if invocation_options is not None:
            raise UnsupportedCapabilityError(
                "The OpenClaw adapter cannot represent provider-specific invocation options."
            )
        self._require_supported_enforcement_route()
        strict_provider_result = session_prefix in STRICT_PROVIDER_SESSION_PREFIXES
        planning_temp_dir = None
        previous_cwd_override = self.execution_cwd_override
        try:
            if (
                session_prefix in {"planning", *STRICT_PROVIDER_SESSION_PREFIXES}
                and self.project_id is not None
            ):
                # Phase 37 Pre-B-F2B-S2: this block's `finally` releases the
                # service's binding, so it must never run on a binding owned
                # by another lifecycle (e.g. a worker dispatch).
                if (
                    self._workspace_binding is not None
                    or getattr(self, "_strict_planning_binding", None) is not None
                ):
                    raise OpenClawAgentSelectionError(
                        "Planning invocation requires an unbound OpenClaw "
                        "runtime; refusing to replace or release a workspace "
                        "binding owned by another lifecycle"
                    )
                project = (
                    self.db.query(Project).filter(Project.id == self.project_id).first()
                )
                if project is None:
                    raise OpenClawSessionError(
                        f"Planning project {self.project_id} was not found"
                    )
                project_workspace = resolve_project_workspace_path(
                    project.workspace_path, project.name
                ).resolve()
                planning_root = (
                    get_effective_runtime_root(self.db)
                    / "planning"
                    / str(self.project_id)
                )
                planning_root.mkdir(parents=True, exist_ok=True)
                planning_temp_dir = tempfile.TemporaryDirectory(
                    prefix="invocation-", dir=planning_root
                )
                runtime_workspace = Path(planning_temp_dir.name).resolve()

                # A throwaway read-only view for the model: symlinks are left
                # out, so no outside-project content can reach the provider.
                copy_project_tree(
                    project_workspace,
                    runtime_workspace,
                    ignore=lambda relative: relative.name in HYDRATION_EXCLUDED_NAMES
                    or is_executor_runtime_scaffold(project_workspace / relative),
                    skip_symlinks=True,
                )
                context = SimpleNamespace(
                    executor="openclaw",
                    runtime_workspace=runtime_workspace,
                    project_workspace=project_workspace,
                    project_id=self.project_id,
                    task_execution_id=None,
                    runtime_root=get_effective_runtime_root(self.db),
                    is_sandboxed=True,
                )
                self.execution_cwd_override = str(runtime_workspace)
                dedicated_agent_id = (
                    self._configured_strict_planning_agent_id()
                    if strict_provider_result
                    else None
                )
                if dedicated_agent_id:
                    self._bind_dedicated_strict_planning_agent(
                        runtime_workspace, dedicated_agent_id
                    )
                else:
                    self.bind_runtime_workspace(context)
                if strict_provider_result:
                    selected_agent_id = self._last_selected_openclaw_agent_id
                    if not selected_agent_id:
                        raise OpenClawAgentSelectionError(
                            "No explicitly selected Protocol v2 planning agent "
                            "matches the bound runtime workspace"
                        )
                    self._configure_strict_provider_controls(selected_agent_id)

            full_cmd = self.build_cli_agent_command(
                prompt,
                source_brain=source_brain,
                timeout_seconds=timeout_seconds,
                session_prefix=session_prefix,
                strict_provider_result=strict_provider_result,
            )
            isolated_temp_dir = None
            if isolate_workspace_context:
                isolated_temp_dir = tempfile.TemporaryDirectory(
                    prefix="openclaw-planning-repair-"
                )
                cwd = isolated_temp_dir.name
            else:
                cwd = self._resolve_execution_cwd()
            try:
                proc, diagnostics = await self._run_cli_prompt_with_diagnostics(
                    full_cmd,
                    timeout_seconds=timeout_seconds,
                    cwd=cwd,
                    prompt=prompt,
                    invocation_kind=session_prefix,
                    isolate_workspace_context=isolate_workspace_context,
                    no_output_timeout_seconds=no_output_timeout_seconds,
                    strict_provider_result=strict_provider_result,
                )
            finally:
                if isolated_temp_dir is not None:
                    isolated_temp_dir.cleanup()
        except subprocess.TimeoutExpired as exc:
            diagnostics = dict(getattr(exc, "runtime_diagnostics", {}) or {})
            evidence = self._finish_active_planning_provider_evidence(
                exception=exc,
                diagnostics=diagnostics,
                partial_content_snapshot=getattr(
                    exc, "provider_evidence_partial_snapshot", None
                ),
            )
            error = OpenClawSessionError(
                f"Prompt invocation timed out after {timeout_seconds}s"
            )
            error.provider_failure_classification = "provider_timeout"
            error.runtime_diagnostics = {**diagnostics, **evidence}
            raise error from exc
        except asyncio.TimeoutError as exc:
            diagnostics = dict(getattr(exc, "runtime_diagnostics", {}) or {})
            evidence = self._finish_active_planning_provider_evidence(
                exception=exc,
                diagnostics=diagnostics,
                partial_content_snapshot=getattr(
                    exc, "provider_evidence_partial_snapshot", None
                ),
            )
            error = OpenClawSessionError(
                f"Prompt invocation timed out after {timeout_seconds}s"
            )
            error.provider_failure_classification = "provider_timeout"
            error.runtime_diagnostics = {**diagnostics, **evidence}
            raise error from exc
        except OpenClawNoOutputTimeoutError as exc:
            diagnostics = dict(getattr(exc, "runtime_diagnostics", {}) or {})
            evidence = self._finish_active_planning_provider_evidence(
                exception=exc,
                diagnostics=diagnostics,
                partial_content_snapshot=getattr(
                    exc, "provider_evidence_partial_snapshot", None
                ),
            )
            exc.runtime_diagnostics = {**diagnostics, **evidence}
            raise
        except asyncio.CancelledError as exc:
            self._finish_active_planning_provider_evidence(
                exception=exc,
                partial_content_snapshot=getattr(
                    exc, "provider_evidence_partial_snapshot", None
                ),
            )
            raise
        finally:
            if planning_temp_dir is not None:
                self.release_runtime_workspace_binding()
                self._release_dedicated_strict_planning_agent()
                self.execution_cwd_override = previous_cwd_override
                planning_temp_dir.cleanup()
        runtime_session_id = full_cmd[full_cmd.index("--session-id") + 1]
        try:
            result = self.parse_cli_response(
                proc,
                expected_session_id=(
                    runtime_session_id
                    if session_prefix.startswith("planning")
                    else None
                ),
                strict_provider_result=strict_provider_result,
            )
        except Exception as exc:
            evidence = self._finish_active_planning_provider_evidence(
                exception=exc,
                diagnostics=diagnostics,
                partial_content_snapshot=self._provider_evidence_partial_snapshot(
                    getattr(proc, "stdout", None), getattr(proc, "stderr", None)
                ),
            )
            diagnostics.update(evidence)
            raise
        evidence = self._finish_active_planning_provider_evidence(
            diagnostics=diagnostics,
            result=result,
            partial_content_snapshot=self._provider_evidence_partial_snapshot(
                getattr(proc, "stdout", None), getattr(proc, "stderr", None)
            ),
        )
        result["runtime_diagnostics"] = {
            **diagnostics,
            **evidence,
            **dict(result.pop("provider_result_diagnostics", {}) or {}),
        }
        return result

    def _log_entry(
        self,
        level: str,
        message: str,
        metadata: Optional[str] = None,
        commit: bool = False,
    ) -> LogEntry:
        """Create database log entry with instance tracking

        Args:
            level: Log level (INFO, WARN, ERROR, etc.)
            message: Log message
            metadata: Optional metadata
            commit: If True, commit immediately. If False, batch commit (default False)

        Returns:
            LogEntry object
        """
        # Get instance_id from session if available
        session_instance_id = None
        if self.session_model:
            session_instance_id = self.session_model.instance_id
        elif self.task_model and self.task_model.project:
            # Fallback: try to get project info from task
            session_instance_id = None  # Will be set by session later

        log_entry = LogEntry(
            session_id=self.session_id,
            session_instance_id=session_instance_id,
            task_id=self.task_id,
            task_execution_id=self.task_execution_id,
            level=level,
            message=message,
            log_metadata=metadata,
        )
        self.db.add(log_entry)
        # Only commit if explicitly requested (for performance)
        if commit:
            self.db.commit()
        return log_entry

    def _log_openclaw_diagnostic(
        self,
        event: OpenClawDiagnosticEvent,
        diagnostics: Dict[str, Any],
        *,
        level: str = "INFO",
        failure_category: str | None = None,
    ) -> bool:
        """Persist only validated metadata; diagnostic logging is best-effort."""

        try:
            metadata = build_openclaw_diagnostic_metadata(
                event, diagnostics, failure_category=failure_category
            )
            # Diagnostics bypass record_live_log, so attach the bound compact
            # invocation reference here; the v2 normalizer revalidates it.
            from app.services.orchestration.invocation_provenance import (
                attach_invocation_provenance,
            )

            metadata = (
                normalize_openclaw_diagnostic_metadata(
                    attach_invocation_provenance(metadata)
                )
                or metadata
            )
            message = openclaw_diagnostic_message(metadata["diagnostic_event"])
            serialized_metadata = json.dumps(metadata, sort_keys=True)
            if isinstance(self.db, Session):
                diagnostic_db = Session(bind=self.db.get_bind())
                try:
                    session_model = getattr(self, "session_model", None)
                    diagnostic_db.add(
                        LogEntry(
                            session_id=getattr(self, "session_id", None),
                            session_instance_id=(
                                getattr(session_model, "instance_id", None)
                                if session_model is not None
                                else None
                            ),
                            task_id=getattr(self, "task_id", None),
                            task_execution_id=getattr(self, "task_execution_id", None),
                            level=level,
                            message=message,
                            log_metadata=serialized_metadata,
                        )
                    )
                    diagnostic_db.commit()
                except Exception:
                    diagnostic_db.rollback()
                    raise
                finally:
                    diagnostic_db.close()
            else:
                self._log_entry(
                    level,
                    message,
                    metadata=serialized_metadata,
                    commit=True,
                )
            return True
        except Exception:
            db = getattr(self, "db", None)
            rollback = getattr(db, "rollback", None)
            if not isinstance(db, Session) and callable(rollback):
                try:
                    rollback()
                except Exception:
                    pass
            logger.debug(
                "[OPENCLAW] Optional metadata-only diagnostic persistence failed"
            )
            return False

    async def start_session(self, task_description: str) -> str:
        """
        Start a session for the given task description

        Args:
            task_description: Description of the task to execute

        Returns:
            OpenClaw session key
        """
        return await self.create_session(task_description)

    async def stop_session(self) -> None:
        """
        Stop the OpenClaw session gracefully

        Raises:
            OpenClawSessionError: If stop fails
        """
        try:
            self._log_entry("INFO", "Stopping OpenClaw session")

            # Cleanup session resources
            await self.cleanup()

            # Only an observed exit of a process this instance owns proves a
            # stop; the API-side runtime owns none (worker revoke does that).
            if self.process is not None and self.process.returncode is not None:
                self._log_entry("INFO", "OpenClaw session stopped")

        except Exception as e:
            error_msg = f"Failed to stop session: {str(e)}"
            self._log_entry("ERROR", error_msg)
            raise OpenClawSessionError(error_msg)

    async def pause_session(self) -> None:
        """
        Pause the OpenClaw session with full checkpoint save

        Saves current execution state including:
        - Session context (task description, project info)
        - Orchestration workflow state (PLANNING, EXECUTING, etc.)
        - Current step index and results from completed steps
        - Tool execution history

        Raises:
            OpenClawSessionError: If pause fails
        """
        try:
            self._log_entry("INFO", "Pausing OpenClaw session with checkpoint")

            # Create checkpoint service instance
            checkpoint_service = CheckpointService(self.db)

            # Get current session context
            context_data = await self.get_session_context()
            task_context = context_data.get("task") or {}
            if self.task_model:
                context_data["task_id"] = self.task_model.id
                context_data["task_description"] = (
                    self.task_model.description or self.task_model.title
                )
                context_data["task_subfolder"] = getattr(
                    self.task_model, "task_subfolder", None
                )
                if self.task_model.project:
                    context_data["project_name"] = self.task_model.project.name
                    if self.task_model.project.workspace_path:
                        from app.services.workspace.project_isolation_service import (
                            resolve_project_workspace_path,
                        )

                        workspace_path = str(
                            resolve_project_workspace_path(
                                self.task_model.project.workspace_path,
                                self.task_model.project.name,
                            )
                        )
                        context_data["workspace_path_override"] = workspace_path
                        if context_data.get(
                            "task_subfolder"
                        ) and not should_execute_in_canonical_project_root(
                            self.task_model,
                            getattr(self.task_model, "execution_profile", None),
                            getattr(self.task_model, "title", None),
                            getattr(self.task_model, "description", None),
                        ):
                            context_data["project_dir_override"] = str(
                                Path(workspace_path) / context_data["task_subfolder"]
                            )
                        else:
                            context_data["project_dir_override"] = workspace_path
            elif task_context:
                context_data["task_id"] = task_context.get("id")
                context_data["task_description"] = task_context.get(
                    "description"
                ) or task_context.get("title")

            # Save orchestration state if available
            orchestration_state = {}
            if hasattr(self, "_orchestration_state"):
                orchestration_state = self._orchestration_state

            # Get step results from execution history
            step_results = []
            try:
                tool_service = ToolTrackingService(self.db)
                executions = tool_service.get_execution_history(
                    session_id=self.session_id, limit=50
                )

                for exec_item in executions:
                    step_results.append(
                        {
                            "step_type": "tool_execution",
                            "tool_name": exec_item.tool_name,
                            "parameters": (
                                json.loads(exec_item.parameters)
                                if isinstance(exec_item.parameters, str)
                                else exec_item.parameters
                            ),
                            "result": exec_item.result,
                            "success": exec_item.success,
                            "executed_at": (
                                exec_item.executed_at.isoformat()
                                if exec_item.executed_at
                                else None
                            ),
                        }
                    )
            except Exception as exc:
                logger.debug("[OPENCLAW] Ignoring tool tracking restore error: %s", exc)

            # Find current step index (last executed step)
            current_step_index = len(step_results) - 1 if step_results else 0

            # Save checkpoint with detailed state
            checkpoint_name = f"paused_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"

            checkpoint_result = checkpoint_service.save_checkpoint(
                session_id=self.session_id,
                checkpoint_name=checkpoint_name,
                context_data=context_data,
                orchestration_state=orchestration_state,
                current_step_index=current_step_index,
                step_results=step_results,
            )

            # Log checkpoint details
            self._log_entry(
                "INFO",
                f"Checkpoint saved: {checkpoint_result['path']} (name: {checkpoint_name})",
            )

            # Terminate the OpenClaw process gracefully
            await self.cleanup()

            self._log_entry(
                "INFO", f"OpenClaw session paused - Checkpoint saved: {checkpoint_name}"
            )

        except Exception as e:
            error_msg = f"Failed to pause session: {str(e)}"
            self._log_entry("ERROR", error_msg)
            raise OpenClawSessionError(error_msg)

    async def resume_session(self, checkpoint_name: Optional[str] = None) -> str:
        """
        Resume a paused session from a checkpoint

        Args:
            checkpoint_name: Specific checkpoint to restore (optional - uses latest if not specified)

        Returns:
            OpenClaw session key for resumed execution

        Raises:
            OpenClawSessionError: If resume fails
        """
        try:
            self._log_entry("INFO", "Resuming OpenClaw session from checkpoint")

            # Create checkpoint service instance
            checkpoint_service = CheckpointService(self.db)

            # Load checkpoint data
            checkpoint_data = checkpoint_service.load_checkpoint(
                session_id=self.session_id, checkpoint_name=checkpoint_name
            )

            # Restore context
            context_data = checkpoint_data.get("context", {})
            orchestration_state = checkpoint_data.get("orchestration_state", {})
            step_results = checkpoint_data.get("step_results", [])
            current_step_index = checkpoint_data.get("current_step_index", 0)

            # Reconstruct task description from context (if available)
            task_description = (
                context_data.get("task_description")
                or context_data.get("description")
                or "Resumed session"
            )

            # Create new OpenClaw session with restored context
            # Include information about resumed execution in the prompt
            resume_context = {
                **context_data,
                "resumed_from_checkpoint": True,
                "checkpoint_name": checkpoint_data.get("checkpoint_name"),
                "completed_steps_count": len(step_results),
                "last_step_index": current_step_index,
                "previous_orchestration_state": orchestration_state.get("status", ""),
                "previous_plan_summary": (
                    json.dumps(orchestration_state.get("plan", []))[:500]
                    if orchestration_state.get("plan")
                    else None
                ),
            }

            # Create OpenClaw session
            session_key = await self.create_session(
                task_description=task_description, context=resume_context
            )

            # Log successful resume with checkpoint info
            self._log_entry(
                "INFO",
                f"OpenClaw session resumed from checkpoint: {checkpoint_data.get('checkpoint_name')}",
            )
            self._log_entry(
                "INFO",
                f"Restored state - Completed steps: {len(step_results)}, Current step index: {current_step_index}, Previous status: {orchestration_state.get('status', 'unknown')}",
            )

            return session_key

        except CheckpointError as e:
            error_msg = f"No valid checkpoint found to resume from: {str(e)}"
            self._log_entry("ERROR", error_msg)
            raise OpenClawSessionError(error_msg)
        except Exception as e:
            error_msg = f"Failed to resume session: {str(e)}"
            self._log_entry("ERROR", error_msg)
            raise OpenClawSessionError(error_msg)

    async def cleanup(self) -> None:
        """Clean up session resources"""
        try:
            self._log_entry("INFO", "Cleaning up OpenClaw session")

            # Terminate any running processes
            if not self.process:
                self._log_entry(
                    "INFO",
                    "Session cleanup: no subprocess owned by this runtime "
                    "instance; nothing terminated",
                )
                return

            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()

            if self.process.returncode is None:
                self._log_entry(
                    "WARN", "Session cleanup: SIGKILL sent, exit not confirmed"
                )
                return

            self._log_entry("INFO", "Session cleanup complete")

        except Exception as e:
            logger.error(f"Cleanup failed: {str(e)}")
