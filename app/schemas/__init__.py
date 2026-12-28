"""Pydantic schemas for API validation"""

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_validator,
)
from typing import Optional, Any, Dict, List, Literal
from datetime import datetime
from enum import Enum

from app.task_intent import TaskIntentMode


class TaskStatusEnum(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    FAILED = "failed"
    DONE = "done"
    CANCELLED = "cancelled"


# Project Schemas
class ProjectBase(BaseModel):
    name: str
    description: Optional[str] = None
    project_rules: Optional[str] = None
    github_url: Optional[str] = None
    branch: Optional[str] = "main"
    workspace_path: Optional[str] = None
    project_type_override: Optional[str] = None


class ProjectCreate(ProjectBase):
    pass


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    project_rules: Optional[str] = None
    github_url: Optional[str] = None
    branch: Optional[str] = None
    workspace_path: Optional[str] = None
    project_type_override: Optional[str] = None


class ProjectResponse(ProjectBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: Optional[datetime] = None
    deleted_at: Optional[datetime] = None
    retired_at: Optional[datetime] = None
    retirement_reason: Optional[str] = None

    @computed_field
    @property
    def lifecycle_status(self) -> str:
        if self.deleted_at is not None:
            return "deleted"
        if self.retired_at is not None:
            return "retired"
        return "active"

    @computed_field
    @property
    def is_launch_eligible(self) -> bool:
        return self.deleted_at is None and self.retired_at is None

    @computed_field
    @property
    def resolved_workspace_path(self) -> str:
        """Absolute runtime path for callers that need filesystem access."""

        from app.services.workspace.project_isolation_service import (
            resolve_project_workspace_path,
        )

        return str(resolve_project_workspace_path(self.workspace_path, self.name))

    @computed_field
    @property
    def project_type(self) -> str:
        """Authoritative project type (Phase 30C metadata authority).

        Metadata only — never used to gate execution, planning,
        orchestration, or provider selection.
        """

        from pathlib import Path

        from app.services.project.project_type_authority import resolve_project_type
        from app.services.workspace.project_isolation_service import (
            resolve_project_workspace_path,
        )

        workspace_path = resolve_project_workspace_path(self.workspace_path, self.name)
        return resolve_project_type(
            Path(workspace_path) if workspace_path else None,
            self.project_type_override,
        )


# Task Schemas
class TaskBase(BaseModel):
    title: str
    description: Optional[str] = None
    execution_profile: Optional[str] = "full_lifecycle"
    intent_mode: TaskIntentMode = TaskIntentMode.DEFAULT
    workflow_stage: Optional[str] = None
    priority: Optional[int] = 0
    plan_position: Optional[int] = None


class TaskCreate(TaskBase):
    project_id: int
    steps: Optional[str] = None  # JSON string of step-by-step plan
    template_id: Optional[str] = None


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = None
    description: Optional[str] = None
    execution_profile: Optional[str] = None
    intent_mode: Optional[TaskIntentMode] = None
    workflow_stage: Optional[str] = None
    priority: Optional[int] = None
    plan_position: Optional[int] = None
    steps: Optional[str] = None
    current_step: Optional[int] = None
    workspace_status: Optional[str] = None
    promotion_note: Optional[str] = None


class DeletionConfirmation(BaseModel):
    """The operator's confirmation of one inspected Candidate's deletions.

    The server derives the authoritative scope from the validated Candidate;
    this only states what the operator was shown. It grants no authority.
    """

    candidate_delta_identity: Optional[str] = None
    deleted_files: List[str] = []


class TaskPromotionRequest(BaseModel):
    note: Optional[str] = None
    task_execution_id: Optional[int] = None
    deletion_confirmation: Optional[DeletionConfirmation] = None


class TaskResponse(TaskBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    plan_id: Optional[int] = None
    status: TaskStatusEnum
    execution_profile: str = "full_lifecycle"

    @field_validator("intent_mode", mode="before")
    @classmethod
    def coerce_intent_mode(cls, v: Any) -> TaskIntentMode:
        return TaskIntentMode.DEFAULT if v is None else TaskIntentMode(v)

    @field_validator("execution_profile", mode="before")
    @classmethod
    def coerce_execution_profile(cls, v: Any) -> str:
        return v if v is not None else "full_lifecycle"

    workflow_stage: Optional[str] = None
    estimated_effort: Optional[str] = None
    plan_position: Optional[int] = None
    steps: Optional[str] = None
    current_step: Optional[int] = 0
    error_message: Optional[str] = None
    workspace_status: Optional[str] = "isolated"
    promotion_note: Optional[str] = None
    promoted_at: Optional[datetime] = None
    task_subfolder: Optional[str] = None
    session_id: Optional[int] = None
    template_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    latest_execution_identity: Optional[Dict[str, Any]] = None
    latest_attempt: Optional[Dict[str, Any]] = None


class PlannerTaskCandidate(BaseModel):
    title: str
    description: Optional[str] = None
    execution_profile: str = "full_lifecycle"
    workflow_stage: Optional[str] = None
    priority: int = 0
    plan_position: Optional[int] = None
    estimated_effort: Optional[str] = None
    include: bool = True


class PlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    title: str
    source_brain: str
    requirement: str
    markdown: str
    status: str
    created_at: datetime
    updated_at: Optional[datetime] = None


class PlanningMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    prompt_id: Optional[str] = None
    content: str
    metadata_json: Optional[dict[str, Any]] = None
    created_at: datetime


class PlanningArtifactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    artifact_type: str
    filename: str
    content: str
    created_at: datetime


class PlanningSessionSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    title: str
    prompt: str
    status: str
    source_brain: str
    protocol_version: str = "v1"
    target_stage: Optional[
        Literal["planning_brief", "structured_task_plan", "full_planning"]
    ] = None
    planning_completion_state: Optional[str] = None
    planning_backend: Optional[str] = None
    planner_model: Optional[str] = None
    reasoning_profile: Optional[str] = None
    configuration_fingerprint: Optional[str] = None
    current_prompt_id: Optional[str] = None
    finalized_plan_id: Optional[int] = None
    committed_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class PlanningSessionResponse(PlanningSessionSummaryResponse):
    last_error: Optional[str] = None
    messages: List[PlanningMessageResponse] = []
    artifacts: List[PlanningArtifactResponse] = []
    tasks_preview: List[PlannerTaskCandidate] = []
    committed_task_ids: List[int] = []
    # Protocol v2 review lifecycle projections.  These remain nullable so
    # Protocol v1 response fields retain their legacy meaning.
    review_state: Optional[str] = None
    pending_review_count: Optional[int] = None
    pending_review_stage: Optional[str] = None
    review_required_reasons: Optional[List[str]] = None
    current_review_id: Optional[str] = None
    allowed_review_actions: Optional[List[str]] = None
    accepted_brief_checkpoint_id: Optional[int] = None
    accepted_brief_checkpoint_hash: Optional[str] = None
    accepted_task_plan_checkpoint_id: Optional[int] = None
    accepted_task_plan_checkpoint_hash: Optional[str] = None
    planning_completion_state: Optional[str] = None
    completion_blockers: Optional[List[str]] = None


class PlanningSessionCreateRequest(BaseModel):
    project_id: int
    prompt: str = Field(min_length=3)
    source_brain: str = "local"
    skip_clarification: bool = False
    protocol_version: str = "v1"
    target_stage: Optional[
        Literal["planning_brief", "structured_task_plan", "full_planning"]
    ] = None


class PlanningSessionRespondRequest(BaseModel):
    response: str = Field(min_length=1)


class PlanningStageAdvanceRequest(BaseModel):
    target_stage: Literal["planning_brief", "structured_task_plan", "full_planning"]
    accepted_brief_checkpoint_id: Optional[int] = None


class PlanningSessionCommitRequest(BaseModel):
    selected_tasks: Optional[List[PlannerTaskCandidate]] = None
    planner_markdown: Optional[str] = None


# Session Schemas
class OrchestrationStateResponse(BaseModel):
    """Backward-compatible typed projection of durable lifecycle authority."""

    current_phase: Optional[str] = None
    terminal_reason: Optional[str] = None
    attempt_status: Optional[str] = None
    attempt_failure_reason: Optional[str] = None
    continuation_pending: bool = False
    continuation_kind: Optional[str] = None
    retry_count: Optional[int] = 0
    retry_eta: Optional[datetime] = None
    logical_terminal: bool = False
    quiescent: bool = False
    last_transition_at: Optional[datetime] = None
    coordinator: Optional[str] = None
    allowed_actions: List[str] = Field(default_factory=list)
    is_terminal: bool = False


class SessionBase(BaseModel):
    name: str
    description: Optional[str] = None


class SessionCreate(SessionBase):
    project_id: int
    task_id: Optional[int] = None
    execution_mode: Optional[str] = "automatic"
    default_execution_profile: Optional[str] = "full_lifecycle"
    dogfood_admission: bool = False


class SessionUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    status: Optional[str] = None
    execution_mode: Optional[str] = None
    default_execution_profile: Optional[str] = None
    last_alert_level: Optional[str] = None
    last_alert_message: Optional[str] = None


class SessionResponse(SessionBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    project_id: int
    task_id: Optional[int] = None
    status: str
    execution_mode: str
    default_execution_profile: str = "full_lifecycle"

    @field_validator("execution_mode", "default_execution_profile", mode="before")
    @classmethod
    def coerce_session_str_fields(cls, v: Any, info: Any) -> str:
        if v is not None:
            return v
        defaults = {
            "execution_mode": "automatic",
            "default_execution_profile": "full_lifecycle",
        }
        return defaults.get(info.field_name, "automatic")

    is_active: bool
    last_alert_level: Optional[str] = None
    last_alert_message: Optional[str] = None
    last_alert_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    resumed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    instance_id: Optional[str] = None
    continuation_task_id: Optional[int] = None
    continuation_kind: Optional[str] = None
    continuation_retry_count: int = 0
    continuation_retry_eta: Optional[datetime] = None
    lifecycle_updated_at: Optional[datetime] = None
    deleted_at: Optional[datetime] = None
    model_lane_label: Optional[str] = None
    model_lane_metadata: Optional[dict[str, Any]] = None
    failure_category: Optional[str] = None
    orchestration_state: Optional[OrchestrationStateResponse] = None


# Log Entry Schemas
class LogEntryBase(BaseModel):
    level: str
    message: str
    metadata: Optional[str] = None


class LogEntryCreate(LogEntryBase):
    session_id: Optional[int] = None
    task_id: Optional[int] = None


class LogEntryResponse(LogEntryBase):
    id: int


# Task Execute Schema
class TaskExecuteRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task: str
    timeout_seconds: int = (
        600  # Increased from 300 to 600 (10 minutes) for complex tasks
    )
    session_id: Optional[int] = None
    task_id: Optional[int] = None
    created_at: Optional[datetime] = None


# Auth Schemas (moved from auth.py to avoid circular imports)
class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str


class TokenData(BaseModel):
    user_id: Optional[int] = None


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserCreate(BaseModel):
    email: EmailStr
    password: str
    name: Optional[str] = None

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("Password must be at least 8 characters")
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 bytes or fewer")
        return value


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: EmailStr
    name: Optional[str] = None
    is_active: bool = True
    created_at: datetime
    updated_at: Optional[datetime] = None


class TokenRefresh(BaseModel):
    refresh_token: str


class APIKeyCreate(BaseModel):
    name: str
    description: Optional[str] = None


class APIKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    name: str
    key: Optional[str] = None
    key_hash: str
    last_used: Optional[datetime] = None
    created_at: datetime


class DevicePairRequest(BaseModel):
    device_name: str
    public_key: str


class DeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    public_key: str
    is_active: bool
    created_at: datetime


class DeviceUnpairResponse(BaseModel):
    success: bool
    message: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password_length(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("New password must be at least 8 characters")
        if len(value.encode("utf-8")) > 72:
            raise ValueError("New password must be 72 bytes or fewer")
        return value


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None


class SystemSettingsUpdateRequest(BaseModel):
    workspace_root: Optional[str] = None
    mobile_api_key: Optional[str] = None
    rotate_mobile_api_key: bool = False
    agent_backend: Optional[str] = None
    agent_model_family: Optional[str] = None
    agent_adaptation_profile: Optional[str] = None
    planning_model_family: Optional[str] = None
    planning_adaptation_profile: Optional[str] = None
    orchestration_policy_profile: Optional[str] = None
    workspace_review_policy: Optional[str] = None

    @field_validator("workspace_review_policy")
    @classmethod
    def validate_workspace_review_policy(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        policy = value.strip()
        allowed = {"auto_publish_all", "hold_nontrivial", "hold_all"}
        if policy not in allowed:
            raise ValueError(
                "workspace_review_policy must be one of: " + ", ".join(sorted(allowed))
            )
        return policy


class AccountSettingsResponse(BaseModel):
    email: EmailStr
    name: Optional[str] = None


class SystemSettingsResponse(BaseModel):
    workspace_root: str
    mobile_base_url: str
    mobile_api_key_configured: bool
    mobile_api_key_preview: Optional[str] = None
    mobile_api_key_source: Optional[str] = None
    openclaw_gateway_url: str
    agent_backend: str
    agent_model_family: str
    agent_adaptation_profile: str
    planning_model_family: str
    planning_adaptation_profile: str
    backend_capabilities: dict[str, Any]
    backend_health: dict[str, Any]
    supported_backends: list[dict[str, Any]] = []
    orchestration_policy_profile: str
    workspace_review_policy: str
    available_policy_profiles: list[dict[str, Any]] = []
    available_adaptation_profiles: list[dict[str, Any]] = []
    runtime_roles: list[dict[str, Any]] = []
    generated_code_execution: dict[str, Any] = {}


class AppSettingsResponse(BaseModel):
    account: AccountSettingsResponse
    system: SystemSettingsResponse


class VerifySignatureRequest(BaseModel):
    message: str
    signature: str
    public_key: str


class VerifySignatureResponse(BaseModel):
    valid: bool
    message: str
