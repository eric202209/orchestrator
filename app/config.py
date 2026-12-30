"""Configuration settings"""

import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import model_validator, field_validator
from typing import Any, List, Optional
from pathlib import Path

from app.runtime_naming import DEBUG_REPAIR_LEGACY_ENV_ALIASES

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_URL = f"sqlite:///{BASE_DIR}/orchestrator.db"
DEFAULT_RUNTIME_ROOT = str(BASE_DIR / "runtime")

READ_ONLY_INSPECTION_TIMEOUT_SECONDS = 30
SIMPLE_LOCAL_COMMAND_TIMEOUT_SECONDS = 60
TASK_WIDE_EXECUTION_TIMEOUT_SECONDS = 1800
CELERY_SOFT_TIME_LIMIT_SECONDS = 3300
CELERY_HARD_TIME_LIMIT_SECONDS = 3600
WORKFLOW_INPUT_BYTES_MIN = 16_384
WORKFLOW_INPUT_BYTES_DEFAULT = 32_768
WORKFLOW_INPUT_BYTES_MAX = 65_536

# Legacy env var aliases kept for deployments using old ORCHESTRATOR_* names.
# Retire individual entries only when: (1) all active deployments confirmed on
# current names; (2) /api/v1/ops/build-identity config_source shows no legacy
# vars in use; (3) a regression test verifies settings load without the alias.
LEGACY_ENV_ALIASES = {
    "ORCHESTRATOR_AGENT_BACKEND": "AGENT_BACKEND",
    "ORCHESTRATOR_AGENT_SECONDARY_BACKEND": "AGENT_SECONDARY_BACKEND",
    "ORCHESTRATOR_AGENT_MODEL_FAMILY": "AGENT_MODEL",
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_ENABLED": "PLANNING_REPAIR_ENABLED",
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_BASE_URL": "PLANNING_REPAIR_BASE_URL",
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_MODEL": "PLANNING_REPAIR_MODEL",
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_API_KEY": "PLANNING_REPAIR_API_KEY",
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_DISABLE_THINKING": (
        "PLANNING_REPAIR_DISABLE_THINKING"
    ),
    "ORCHESTRATOR_PLANNING_REPAIR_DIRECT_TIMEOUT_SECONDS": (
        "PLANNING_REPAIR_TIMEOUT_SECONDS"
    ),
    **DEBUG_REPAIR_LEGACY_ENV_ALIASES,
    "ORCHESTRATOR_TRACE_EXPORTER_BACKEND": "TRACE_EXPORTER_BACKEND",
    "ORCHESTRATOR_LANGFUSE_ENABLED": "LANGFUSE_ENABLED",
    "ORCHESTRATOR_ADMIN_EMAILS": "ADMIN_EMAILS",
    "ORCHESTRATOR_MOBILE_BASE_URL": "MOBILE_BASE_URL",
    "ORCHESTRATOR_FORCE_INLINE_PLANNING": "INLINE_PLANNING",
    "ORCHESTRATOR_WORKSPACE_REVIEW_POLICY": "WORKSPACE_REVIEW_POLICY",
}


# Retired feature switches.  Unknown settings are ignored, but an explicit
# request to enable a retired feature must not silently run other behavior.
RETIRED_FEATURE_SWITCHES = {
    "ENABLE_TYPED_GROUNDING_COORDINATOR": "P47-ARCH-20 retired typed grounding",
}
_TRUTHY_SETTING_VALUES = frozenset({"1", "true", "t", "yes", "y", "on"})


# Constrained profiles: the plan-step limit, then ceilings that only lower a
# configured value.
_CONSTRAINED_PROFILE_LIMITS = (
    3,
    {
        "PLANNING_REPAIR_TIMEOUT_SECONDS": 45,
        "PLANNING_SYNTHESIS_TIMEOUT_SECONDS": 90,
        "REPLAN_SYNTHESIS_TIMEOUT_SECONDS": 30,
        "COMPLETION_REPAIR_TIMEOUT_SECONDS": 60,
        "KNOWLEDGE_MAX_ITEMS": 1,
        "KNOWLEDGE_MAX_TOTAL_CHARS": 800,
    },
)
_RUNTIME_PROFILE_LIMITS = {
    "low_resource": _CONSTRAINED_PROFILE_LIMITS,
    "compact_local": _CONSTRAINED_PROFILE_LIMITS,
    "medium": (
        6,
        {
            "PLANNING_REPAIR_TIMEOUT_SECONDS": 60,
            "PLANNING_SYNTHESIS_TIMEOUT_SECONDS": 120,
            "REPLAN_SYNTHESIS_TIMEOUT_SECONDS": 38,
            "COMPLETION_REPAIR_TIMEOUT_SECONDS": 90,
            "KNOWLEDGE_MAX_ITEMS": 2,
            "KNOWLEDGE_MAX_TOTAL_CHARS": 1400,
        },
    ),
}


class Settings(BaseSettings):
    """Application settings"""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        populate_by_name=True,
        extra="ignore",
    )

    @model_validator(mode="before")
    @classmethod
    def apply_legacy_env_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        for legacy_name, current_name in LEGACY_ENV_ALIASES.items():
            if current_name not in normalized and legacy_name in normalized:
                normalized[current_name] = normalized[legacy_name]
        return normalized

    @model_validator(mode="before")
    @classmethod
    def refuse_enabled_retired_features(cls, data: Any) -> Any:
        values = data if isinstance(data, dict) else {}
        for name, reason in RETIRED_FEATURE_SWITCHES.items():
            for value in (values.get(name), os.environ.get(name)):
                if str(value).strip().lower() in _TRUTHY_SETTING_VALUES:
                    raise ValueError(
                        f"{name} is enabled but {reason}; remove the setting"
                    )
        return data

    # Project
    PROJECT_NAME: str = "AI Dev Agent Orchestrator"
    VERSION: str = "0.1.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"
    # Explicit control-plane-only development mode; never enables task execution.
    DEV_API_ONLY: bool = False
    # Capability gate for a normal control-plane process. The default keeps
    # existing product behavior; a bounded non-execution startup can keep
    # authentication and Project/Task CRUD available while refusing dispatch,
    # provider checks, and automatic recovery.
    EXECUTION_ENABLED: bool = True

    # CORS
    @property
    def CORS_ORIGINS(self) -> List[str]:
        return [
            "http://localhost:3000",
            "http://localhost:5173",
            "http://localhost:8080",
            "http://localhost:8000",  # Keep for OpenClaw dashboard
            "http://127.0.0.1:3000",
            "http://127.0.0.1:5173",
            "http://127.0.0.1:8080",
            "http://127.0.0.1:8000",
        ]

    # Built dashboard (vite build output) served by the API; empty means none.
    DASHBOARD_DIST_DIR: str = ""

    # Database
    # Absolute path derived from config.py location — CWD-independent.
    DATABASE_URL: str = DEFAULT_DATABASE_URL

    # Phase 39 one-shot authorization remains explicitly disabled until a
    # separately reviewed implementation connects a complete binding and a
    # supervisor-backed execution path.
    ONE_SHOT_EXECUTION_ENABLED: bool = False
    # F2 trusted Supervisor endpoint. Both unset: no Supervisor (dispatch is
    # refused). Partial or invalid values are refused, never guessed. Kept as
    # strings so a malformed value cannot break settings loading.
    ONE_SHOT_SUPERVISOR_SOCKET: Optional[str] = None
    ONE_SHOT_SUPERVISOR_UID: Optional[str] = None

    # Phase 40E-4R3B-1 workflow budget lifecycle binding. Disabled by default:
    # no workflow is created and every attempt stays LEGACY_UNENFORCED. When
    # enabled, the policy fields must form a valid R3A policy or every
    # lifecycle boundary fails closed; nothing here is a default budget.
    WORKFLOW_BUDGET_ENFORCEMENT_ENABLED: bool = False
    WORKFLOW_BUDGET_POLICY_ID: str = ""
    WORKFLOW_BUDGET_POLICY_VERSION: str = ""
    WORKFLOW_BUDGET_MAX_REQUESTS: int = 0
    WORKFLOW_BUDGET_MAX_DURATION_SECONDS: int = 0
    # Final serialized provider-request bound. The lifecycle policy version
    # snapshots this value for every admitted workflow.
    WORKFLOW_BUDGET_MAX_INPUT_BYTES: int = WORKFLOW_INPUT_BYTES_DEFAULT
    # P52-EXEC-06 experiment: Task IDs, separated by commas, that the iterative
    # executor works on instead of Planning. Empty switches it off.
    ITERATIVE_EXECUTOR_TASK_IDS: str = ""

    @field_validator("DATABASE_URL")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Keep local SQLite DBs anchored to this project, not caller CWD."""

        database_url = str(value or "").strip() or DEFAULT_DATABASE_URL
        sqlite_prefix = "sqlite:///"
        if not database_url.startswith(sqlite_prefix):
            return database_url

        raw_path = database_url[len(sqlite_prefix) :]
        sqlite_path = raw_path.split("?", 1)[0]
        if sqlite_path in {"", ":memory:"}:
            return database_url

        path = Path(sqlite_path)
        if path.name == "app.db":
            return DEFAULT_DATABASE_URL
        if not path.is_absolute():
            suffix = ""
            if "?" in raw_path:
                suffix = "?" + raw_path.split("?", 1)[1]
            return f"sqlite:///{(BASE_DIR / path).resolve()}{suffix}"
        return database_url

    # Connection pool sizing for this process's SQLAlchemy engine (uvicorn
    # API and each Celery worker process each own a separate pool onto the
    # same database). Defaults sized for a few concurrent daily-driver
    # sessions plus normal dashboard polling; see
    # docs/roadmap/done/phase19/phase19b-db-concurrency-soak-test-report.md
    # for the soak test that found size=5/overflow=10 (15 total) exhausted
    # under that load and required these to be raised.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20

    # Auth
    SECRET_KEY: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15  # 15-minute access token (short-lived)
    SESSION_COOKIE_NAME: str = "orchestrator_session"
    SESSION_COOKIE_MAX_AGE: int = 604800  # 7 days in seconds
    WEBSOCKET_TICKET_EXPIRY_SECONDS: int = 30  # 30-second WebSocket ticket
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 60
    AUTH_RATE_LIMIT_MAX_ATTEMPTS: int = 5
    API_RATE_LIMIT_WINDOW_SECONDS: int = 60
    API_RATE_LIMIT_MAX_ATTEMPTS: int = 20
    ALLOW_TEST_ENDPOINTS: bool = False

    # OpenClaw integration
    # Default to the local OpenClaw gateway, not the LLM-only port.
    OPENCLAW_GATEWAY_URL: str = "http://127.0.0.1:8000"
    OPENCLAW_API_KEY: str = ""
    OPENCLAW_CLI_PATH: str = ""
    OPENCLAW_CLI_ARGS: str = ""
    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_CHAT_COMPLETIONS_BASE_URL: str = ""
    OPENAI_CHAT_COMPLETIONS_API_KEY: str = ""
    OPENAI_CHAT_COMPLETIONS_MODEL: str = ""
    OPENAI_CHAT_COMPLETIONS_TEMPERATURE: float = 0.1
    OPENAI_CHAT_COMPLETIONS_TOP_P: Optional[float] = None
    OPENAI_CHAT_COMPLETIONS_REPEAT_PENALTY: Optional[float] = None
    # Deployment-owned Chat Completions ``reasoning_effort`` sent when a role
    # disables reasoning on a generic endpoint. Unset keeps the provider
    # default for unknown models (CORE-09).
    OPENAI_CHAT_COMPLETIONS_REASONING_EFFORT: Optional[str] = None
    MOBILE_GATEWAY_API_KEY: str = ""
    AGENT_BACKEND: str = (
        "local_openclaw"  # BACKEND_COUPLING: default names OpenClaw directly; future backends register here
    )
    AGENT_SECONDARY_BACKEND: Optional[str] = None
    PLANNING_PROVIDER: str = "openclaw"
    # Full provider response capture is opt-in and intended for bounded
    # development investigations; normal deployments retain metadata only.
    PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE: bool = False
    # Same opt-in capture for bounded DEBUG repair provider responses.
    # Observability only: it never changes DEBUG output or admission.
    DEBUG_REPAIR_PROVIDER_RESPONSE_EVIDENCE_CAPTURE: bool = False
    # Development-only opt-in for providers verified to implement strict JSON
    # Schema output. All Plan validators still run after generation.
    PLANNING_JSON_SCHEMA_MODE_ENABLED: bool = False
    PLANNING_DIRECT_BASE_URL: str = ""
    PLANNING_DIRECT_MODEL: str = ""
    PLANNING_DIRECT_API_KEY: str = ""
    PLANNING_DIRECT_TIMEOUT_SECONDS: int = 360
    PLANNING_DIRECT_MAX_COMPLETION_TOKENS: int = 16384
    PLANNING_DIRECT_TEMPERATURE: float = 0.0
    PLANNING_BACKEND: Optional[str] = None
    EXECUTION_BACKEND: Optional[str] = None
    # Opt-in deployment contract for machines that intentionally expose one
    # direct inference runtime and one generation model to every lifecycle
    # role.  False preserves the existing role-specific GX10 configuration.
    LOW_RESOURCE_SINGLE_MODEL: bool = False
    DEBUG_REPAIR_BACKEND: Optional[str] = None
    # The historical repair lanes are OpenAI-compatible chat endpoints. An
    # explicit environment value still owns the backend choice; this default
    # only makes the existing repair connection representable by the registry.
    REPAIR_BACKEND: Optional[str] = "openai_chat_completions"
    COMPLETION_REPAIR_BACKEND: Optional[str] = None
    LOCAL_OPENCLAW_MAX_PARALLEL_SESSIONS: int = 1
    # Generation requests of any kind, not only Planning, that one model server
    # may get at the same time.
    # Declares what every configured server can serve; Planning through the
    # OpenClaw CLI always gets one.
    PLANNING_MAX_PARALLEL_REQUESTS: int = 1
    ENABLE_TEST_RUNTIME_BACKENDS: bool = False
    AGENT_MODEL: str = "local"
    PLANNER_MODEL: str = ""
    EXECUTION_MODEL: str = ""
    EXECUTION_CONTEXT_TOKENS: Optional[int] = None
    PLANNING_ADAPTATION_PROFILE: Optional[str] = None
    EXECUTION_ADAPTATION_PROFILE: Optional[str] = None
    REPAIR_ADAPTATION_PROFILE: Optional[str] = None
    DEBUG_REPAIR_ADAPTATION_PROFILE: Optional[str] = None
    PLANNING_REPAIR_ENABLED: bool = True
    # Empty means repair is not configured; it is never sent to a guessed server.
    PLANNING_REPAIR_BASE_URL: str = ""
    PLANNING_REPAIR_MODEL: str = ""
    # Effective context declared by the selected repair deployment.  This is
    # provider-neutral because OpenAI-compatible and native providers may
    # expose different native limits for the same model.
    PLANNING_REPAIR_CONTEXT_TOKENS: Optional[int] = None
    COMPLETION_REPAIR_MODEL: str = ""
    COMPLETION_REPAIR_ADAPTATION_PROFILE: Optional[str] = None
    # Candidate Repair generation budget. Deployment-owned, like the backend,
    # model and adaptation profile above: generation latency depends on the
    # bound model, quantization, serving runtime, contention and hardware, so
    # the deployment that binds the role also binds its budget. 120s is the
    # bounded default and reproduces the historical application-policy value
    # when a deployment sets nothing.
    COMPLETION_REPAIR_TIMEOUT_SECONDS: int = 120
    PLANNING_REPAIR_API_KEY: str = ""
    PLANNING_REPAIR_DISABLE_THINKING: bool = True
    DEBUG_REPAIR_DIRECT_ENABLED: bool = True
    DEBUG_REPAIR_BASE_URL: str = ""
    DEBUG_REPAIR_MODEL: str = ""
    DEBUG_REPAIR_CONTEXT_TOKENS: Optional[int] = None
    DEBUG_REPAIR_API_KEY: str = ""
    DEBUG_REPAIR_DISABLE_THINKING: bool = True

    PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA: bool = False
    PLANNING_DIRECT_SKIP_PROMPT_CHAR_THRESHOLD: int = 0
    # Validated value: 240s. 0 = disabled (falls back to PLANNING_REPAIR_TIMEOUT_SECONDS).
    # Sessions 597-603 timed out with the prior default of 0; 240s resolved all failures.
    PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS: int = 240
    PLANNING_REPAIR_TIMEOUT_SECONDS: int = 90
    PLANNING_SYNTHESIS_TIMEOUT_SECONDS: int = 180
    REPLAN_SYNTHESIS_TIMEOUT_SECONDS: int = 45
    TRACE_EXPORTER_BACKEND: str = "local_json"
    LANGFUSE_ENABLED: bool = False
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_BASE_URL: str = ""
    LANGFUSE_ENVIRONMENT: str = "development"
    ADMIN_EMAILS: str = ""

    # Mobile app configuration
    MOBILE_BASE_URL: str = "http://localhost:8080/api/v1"

    # Demo mode flag - set to True for testing, False for real execution
    DEMO_MODE: bool = False  # Disabled (real execution enabled)
    ALLOW_TEST_KEYPAIR_ENDPOINT: bool = False
    INLINE_PLANNING: bool = False
    WORKSPACE_REVIEW_POLICY: str = "hold_nontrivial"
    # Orchestrator-owned runtime root for Task Execution Sandboxes. The
    # canonical deployment keeps this state below the application directory;
    # project workspaces remain under the separate Project Workspace Root.
    RUNTIME_ROOT: str = DEFAULT_RUNTIME_ROOT
    # Explicit repository root used by Worker boot identity evidence. This is
    # intentionally derived from this config module, never from process cwd.
    WORKER_SOURCE_ROOT: str = str(BASE_DIR)
    # Phase 39B: absolute path of the independently operator-approved
    # candidate pin. Boot records its identity; controlled dispatch reloads it
    # to reject replacement or expiry. Empty means identity stays inconclusive.
    # Must live outside WORKER_SOURCE_ROOT and the controlled runtime root.
    WORKER_CANDIDATE_PIN_PATH: str = ""
    # Optional complete trust-boundary root used by the controlled runtime.
    # Empty retains the existing production check against RUNTIME_ROOT.
    WORKER_CANDIDATE_PIN_PROTECTED_ROOT: str = ""
    # Opt-in used only by the isolated development runtime. Production
    # ordinary dispatch keeps its existing policy unless explicitly enabled.
    CONTROLLED_WORKER_IDENTITY_REQUIRED: bool = False
    CONTROLLED_WORKER_NODE_IDENTITY: str = ""
    # RTO1: explicit OpenClaw template identity. Empty means no normal
    # OpenClaw invocation is eligible; selection must never fall back to the
    # ProjectRoot agent, main, or a generic workspace.
    OPENCLAW_RUNNER_AGENT_ID: str = ""
    # Phase 23D-6: canonical-project-root dispatch executes OpenClaw inside an
    # allocated Task Execution Sandbox by default. Operators can still set this
    # False as an emergency compatibility override.
    RUNTIME_WORKSPACE_ENABLED: bool = True
    # Experimental: inject ProjectStateSummary into Task 2+ planning context.
    # Off by default. Characterization only — no effect on any runtime path when False.
    PSS_CONTINUATION_INJECTION_ENABLED: bool = False
    # Slice H: write WorkingMemory to .agent/working_memory.json after task success.
    # Off by default. No injection; persistence only.
    WORKING_MEMORY_PERSISTENCE_ENABLED: bool = False
    # Slice I: render WorkingMemory to a text block (for testing/debugging only).
    # Off by default. Does not inject into planner.
    WORKING_MEMORY_RENDER_ENABLED: bool = False
    # Slice J: inject rendered WorkingMemory into Task 2+ planning context.
    # Off by default. Requires WORKING_MEMORY_PERSISTENCE_ENABLED and injection gate.
    WORKING_MEMORY_INJECTION_ENABLED: bool = False
    # RepoMemory injection: prepend single-line structural facts to project_context.
    # Off by default. Read-only; load only, never rebuilds during prompt assembly.
    # No effect on planning behavior when False.
    REPO_MEMORY_INJECTION_ENABLED: bool = False
    # Has no effect any more; it stays because the worker identity records it.
    ARTIFACT_CONTINUATION_ENABLED: bool = False
    # HG-P1a: dedicated HumanGuidance table.
    # When False (default), the existing LogEntry path for operator-guidance is authoritative.
    # When True, the new table is the authority (enabled in HG-P1b+).
    HUMAN_GUIDANCE_TABLE_ENABLED: bool = False

    # HG-P1c-2: heuristic conflict detection between active guidance and task descriptions.
    # Warning-only — no task rejection, no planner mutation, no WM mutation.
    # Only runs when HUMAN_GUIDANCE_TABLE_ENABLED=True.
    HUMAN_GUIDANCE_CONFLICT_DETECTION_ENABLED: bool = False

    # PR20-A1: at completion candidate validation, also run pytest commands
    # quoted in the task's explicit "Acceptance criteria:" section. Off by
    # default; failures and refusals are non-repairable errors.
    TASK_ACCEPTANCE_VERIFICATION_ENABLED: bool = False

    @field_validator("AGENT_SECONDARY_BACKEND")
    @classmethod
    def validate_agent_secondary_backend(cls, value: Optional[str]) -> Optional[str]:
        backend = str(value or "").strip()
        if not backend:
            return None
        allowed_chars = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
        normalized = backend.lower()
        if normalized != backend or any(ch not in allowed_chars for ch in backend):
            raise ValueError(
                "AGENT_SECONDARY_BACKEND must be a registered backend id using "
                "lowercase letters, numbers, underscores, or hyphens"
            )
        return backend

    @field_validator("WORKSPACE_REVIEW_POLICY")
    @classmethod
    def validate_workspace_review_policy(cls, value: str) -> str:
        policy = str(value or "").strip() or "hold_nontrivial"
        allowed = {"auto_publish_all", "hold_nontrivial", "hold_all"}
        if policy not in allowed:
            raise ValueError(
                "WORKSPACE_REVIEW_POLICY must be one of: " + ", ".join(sorted(allowed))
            )
        return policy

    # Celery Task Queue
    CELERY_BROKER_URL: str = "redis://localhost:6379/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/1"
    CELERY_QUEUE_NAME: str = "celery"

    # E8 lost-continuation-delivery reconciliation.  A durable retry_pending
    # marker becomes reconciliation-eligible only after its own
    # continuation_retry_eta plus this grace, so a legitimately delayed
    # delivery keeps its intended time.  The suppression window bounds how
    # long one recorded republication keeps a second reconciler from
    # publishing the same durable identity again.
    CONTINUATION_RECONCILIATION_GRACE_SECONDS: int = 180
    CONTINUATION_RECONCILIATION_REPUBLISH_SUPPRESSION_SECONDS: int = 900
    CONTINUATION_RECONCILIATION_INSPECT_TIMEOUT_SECONDS: float = 1.5
    CONTINUATION_RECONCILIATION_MAX_CANDIDATES: int = 50
    CHECKPOINT_DIR: str = str(BASE_DIR / "checkpoints")

    # GitHub
    GITHUB_TOKEN: str = ""
    GITHUB_WEBHOOK_SECRET: str = ""

    # Data Retention (soft delete cleanup)
    SOFT_DELETE_RETENTION_DAYS: int = (
        30  # Automatically purge soft-deleted projects after 30 days
    )

    # Knowledge Layer
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_COLLECTION_NAME: str = "knowledge"
    # Embedding provider: "auto" | "openai" | "ollama"
    # "auto" uses OpenAI when OPENAI_API_KEY is set, otherwise falls back to Ollama.
    EMBEDDING_PROVIDER: str = "auto"
    OPENAI_EMBEDDING_MODEL: str = "text-embedding-3-small"
    # Ollama runs on the host; orchestrator reaches it via host.docker.internal.
    OLLAMA_BASE_URL: str = "http://host.docker.internal:11434"
    OLLAMA_EMBEDDING_MODEL: str = "nomic-embed-text"
    # 0 = auto (1536 for openai, 768 for ollama nomic-embed-text)
    EMBEDDING_DIM: int = 0
    KNOWLEDGE_CONTENT_MAX_CHARS: int = 800
    KNOWLEDGE_MAX_ITEMS: int = 3
    KNOWLEDGE_MAX_TOTAL_CHARS: int = 2000
    # Automatic coding-workflow retrieval can be intentionally disabled while
    # preserving explicit Knowledge library operations and readiness checks.
    KNOWLEDGE_AUTOMATIC_RETRIEVAL_ENABLED: bool = True

    # Local Ollama model. Set this per machine to a model actually pulled on
    # the host Ollama server when direct_ollama is used.
    OLLAMA_AGENT_MODEL: str = ""
    # Tokens passed as num_ctx to Ollama. Override per deployment when the model
    # and hardware can support a larger context.
    OLLAMA_NUM_CTX: int = 4096
    # Optional planning-only request timeout for direct_ollama, in seconds.
    # 0 means use the orchestration profile timeout. Set this in .env for
    # slower local planning models without changing code between machines.
    OLLAMA_PLANNING_TIMEOUT_SECONDS: int = 0

    # Execution profile: "standard", "medium", "low_resource", or "compact_local".
    # Capability-based: low_resource for constrained deployments where local
    # models and memory budgets are minimal; compact_local for governed
    # low-end local-lane validation; medium for moderate-capacity deployments.
    # NOTE: this profile covers execution/runtime capacity only. Planning/repair
    # lane capability is a separate axis (conceptual "planning_lane_profile",
    # It has no runtime effect unless the explicit lane env vars are set
    # (PLANNING_BACKEND, PLANNING_REPAIR_BASE_URL/MODEL/API_KEY — which must move together).
    RUNTIME_PROFILE: str = "standard"
    MAX_PLAN_STEPS: int = 10

    # Timeout ladder: inspection < simple command < verification < task budget
    # < Celery soft < Celery hard.  300s exceeds the measured 122.776s pytest
    # workload while remaining below every outer execution limit.
    READ_ONLY_INSPECTION_TIMEOUT_SECONDS: int = READ_ONLY_INSPECTION_TIMEOUT_SECONDS
    SIMPLE_LOCAL_COMMAND_TIMEOUT_SECONDS: int = SIMPLE_LOCAL_COMMAND_TIMEOUT_SECONDS
    LOCAL_VERIFICATION_TIMEOUT_SECONDS: int = 300

    @field_validator(
        "EXECUTION_CONTEXT_TOKENS",
        "PLANNING_REPAIR_CONTEXT_TOKENS",
        "DEBUG_REPAIR_CONTEXT_TOKENS",
        mode="before",
    )
    @classmethod
    def blank_context_is_not_declared(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("COMPLETION_REPAIR_TIMEOUT_SECONDS")
    @classmethod
    def validate_completion_repair_timeout(cls, value: int) -> int:
        if value <= 0 or value > TASK_WIDE_EXECUTION_TIMEOUT_SECONDS:
            raise ValueError(
                "COMPLETION_REPAIR_TIMEOUT_SECONDS must be between 1 and "
                f"{TASK_WIDE_EXECUTION_TIMEOUT_SECONDS} seconds"
            )
        return value

    @field_validator("WORKFLOW_BUDGET_MAX_INPUT_BYTES")
    @classmethod
    def validate_workflow_budget_max_input_bytes(cls, value: int) -> int:
        if type(value) is not int or not (
            WORKFLOW_INPUT_BYTES_MIN <= value <= WORKFLOW_INPUT_BYTES_MAX
        ):
            raise ValueError(
                "WORKFLOW_BUDGET_MAX_INPUT_BYTES must be an integer in ["
                f"{WORKFLOW_INPUT_BYTES_MIN}, {WORKFLOW_INPUT_BYTES_MAX}]"
            )
        return value

    @field_validator("ITERATIVE_EXECUTOR_TASK_IDS")
    @classmethod
    def validate_iterative_executor_task_ids(cls, value: str) -> str:
        if value.strip() and not all(
            part.strip().isdecimal() for part in value.split(",")
        ):
            raise ValueError("ITERATIVE_EXECUTOR_TASK_IDS must be Task IDs")
        return value

    def uses_iterative_executor(self, task_id: Any) -> bool:
        listed = self.ITERATIVE_EXECUTOR_TASK_IDS
        return bool(listed.strip()) and task_id in {
            int(part) for part in listed.split(",")
        }

    @field_validator("PLANNING_MAX_PARALLEL_REQUESTS")
    @classmethod
    def validate_planning_max_parallel_requests(cls, value: int) -> int:
        if not 1 <= value <= 64:
            raise ValueError("PLANNING_MAX_PARALLEL_REQUESTS must be between 1 and 64")
        return value

    @field_validator("RUNTIME_PROFILE")
    @classmethod
    def validate_runtime_profile(cls, value: str) -> str:
        profile = str(value or "standard").strip()
        if profile not in {"standard", "medium", "low_resource", "compact_local"}:
            raise ValueError(
                "RUNTIME_PROFILE must be 'standard', 'medium', 'low_resource', "
                "or 'compact_local'"
            )
        return profile

    @model_validator(mode="after")
    def apply_runtime_profile(self) -> "Settings":
        profile = _RUNTIME_PROFILE_LIMITS.get(self.RUNTIME_PROFILE)
        if profile is not None:
            plan_steps, ceilings = profile
            for name, ceiling in ceilings.items():
                if getattr(self, name) > ceiling:
                    setattr(self, name, ceiling)
            self.MAX_PLAN_STEPS = plan_steps
        if not (
            self.READ_ONLY_INSPECTION_TIMEOUT_SECONDS
            < self.SIMPLE_LOCAL_COMMAND_TIMEOUT_SECONDS
            < self.LOCAL_VERIFICATION_TIMEOUT_SECONDS
            < TASK_WIDE_EXECUTION_TIMEOUT_SECONDS
            < CELERY_SOFT_TIME_LIMIT_SECONDS
            < CELERY_HARD_TIME_LIMIT_SECONDS
        ):
            raise ValueError(
                "Timeout policy must satisfy inspection < simple < verification "
                "< task-wide < Celery soft < Celery hard"
            )
        return self


settings = Settings()


def validate_runtime_secrets() -> None:
    """Fail fast if production-critical secrets are unset or still defaulted."""
    import logging

    logger = logging.getLogger(__name__)

    test_runtime_backend_names = {"stub_success", "stub_capacity"}

    def _is_enabled_test_runtime_backend(backend_name: str | None) -> bool:
        return (
            settings.ENABLE_TEST_RUNTIME_BACKENDS
            and (backend_name or "").strip() in test_runtime_backend_names
        )

    if not settings.SECRET_KEY:
        raise RuntimeError(
            "SECRET_KEY is unset; configure a unique SECRET_KEY before starting the API"
        )
    if settings.DEV_API_ONLY:
        if settings.ENVIRONMENT != "development":
            raise RuntimeError("DEV_API_ONLY requires ENVIRONMENT=development")
        # Authentication still needs its signing key. No execution backend is
        # needed or probed when every executable route/submission is disabled.
        return
    if not settings.EXECUTION_ENABLED:
        # Authentication and normal control-plane CRUD do not require a
        # broker, provider, or execution backend. The API middleware and
        # Celery guard independently refuse execution submissions.
        return

    from app.services.agents.agent_backends import (
        UnsupportedAgentBackendError,
        require_backend_descriptor,
    )

    def _validate(env_name: str, backend_name: str, *, required: bool = True) -> None:
        if _is_enabled_test_runtime_backend(backend_name):
            logger.warning(
                "%s uses test-only runtime backend: %s", env_name, backend_name
            )
            return
        try:
            descriptor = require_backend_descriptor(backend_name)
        except UnsupportedAgentBackendError as exc:
            raise RuntimeError(
                f"{env_name}='{backend_name}' is invalid: {exc}"
            ) from exc
        missing = [
            var
            for var in descriptor.config.required_env_vars
            if not str(getattr(settings, var, "")).strip()
        ]
        problem = ""
        if missing:
            problem = "requires env var(s) not set: " + ", ".join(missing)
        elif env_name == "AGENT_BACKEND" and not descriptor.health.ready:
            problem = "is not ready: " + ", ".join(descriptor.health.errors)
        if not problem:
            logger.info("%s: %s", env_name, descriptor.name)
        elif required:
            raise RuntimeError(f"{env_name}='{backend_name}' {problem}")
        else:
            logger.warning(
                "%s='%s' %s; no role falls back to it", env_name, backend_name, problem
            )

    # AGENT_BACKEND is only the fallback of roles without their own backend.
    # Debug and completion repair fall back to REPAIR_BACKEND first, so these
    # three settings decide whether anything still needs it.
    every_role_configured = all(
        (settings.PLANNING_BACKEND, settings.EXECUTION_BACKEND, settings.REPAIR_BACKEND)
    )
    _validate(
        "AGENT_BACKEND", settings.AGENT_BACKEND, required=not every_role_configured
    )
    for env_name in (
        "PLANNING_BACKEND",
        "EXECUTION_BACKEND",
        "DEBUG_REPAIR_BACKEND",
        "REPAIR_BACKEND",
    ):
        role_backend = getattr(settings, env_name)
        if role_backend:
            _validate(env_name, role_backend)
    if settings.LOW_RESOURCE_SINGLE_MODEL:
        ignored = [
            name
            for name in (
                "PLANNING_REPAIR_BASE_URL",
                "PLANNING_REPAIR_MODEL",
                "DEBUG_REPAIR_BASE_URL",
                "DEBUG_REPAIR_MODEL",
                "COMPLETION_REPAIR_MODEL",
            )
            if getattr(settings, name)
        ]
        if ignored:
            logger.warning(
                "LOW_RESOURCE_SINGLE_MODEL uses one model for every role and "
                "ignores: %s",
                ", ".join(ignored),
            )
    if (
        settings.REPAIR_BACKEND == "openai_chat_completions"
        and not settings.LOW_RESOURCE_SINGLE_MODEL
        and not (settings.PLANNING_REPAIR_BASE_URL and settings.PLANNING_REPAIR_MODEL)
    ):
        logger.warning(
            "Repair is not configured: set PLANNING_REPAIR_BASE_URL and "
            "PLANNING_REPAIR_MODEL"
        )


# Minimum safe timeout for local_openclaw direct planning calls.
# Below this value, cold-start Qwen models consistently time out.
LOCAL_OPENCLAW_SAFE_TIMEOUT_SECONDS = 120
LOCAL_OPENCLAW_VALIDATED_TIMEOUT_SECONDS = 240


def warn_local_openclaw_timeout() -> None:
    """Warn at startup if the local_openclaw direct-planning timeout may be too short."""
    import logging

    logger = logging.getLogger(__name__)

    effective_planning_backend = (
        settings.PLANNING_BACKEND or settings.AGENT_BACKEND or ""
    ).strip()
    if effective_planning_backend != "local_openclaw":
        return

    timeout = settings.PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS
    if timeout >= LOCAL_OPENCLAW_SAFE_TIMEOUT_SECONDS:
        return

    logger.warning(
        "local_openclaw planning timeout is below the safe threshold: "
        "PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS=%d "
        "(0 = disabled, falls back to PLANNING_REPAIR_TIMEOUT_SECONDS=%d). "
        "Validated value: %d. "
        "Short timeouts caused repeated backend_timeout failures on cold Qwen starts.",
        timeout,
        settings.PLANNING_REPAIR_TIMEOUT_SECONDS,
        LOCAL_OPENCLAW_VALIDATED_TIMEOUT_SECONDS,
    )
