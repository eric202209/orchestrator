export interface Project {
  id: number;
  name: string;
  description: string | null;
  project_rules?: string | null;
  github_url: string | null;
  branch: string;
  workspace_path?: string | null;
  resolved_workspace_path?: string;
  created_at: string;
  updated_at: string | null;
}

/** How a run works: step by step from a Plan, or by acting and observing. */
export type CodingWorkflow = 'plan' | 'iterative';

export interface Task {
  id: number;
  project_id: number;
  plan_id?: number | null;
  session_id?: number | null;
  title: string;
  description: string | null;
  status: TaskStatus;
  execution_profile: ExecutionProfile;
  coding_workflow?: CodingWorkflow | null;
  priority: number;
  estimated_effort?: string | null;
  plan_position?: number | null;
  steps: string | null;
  current_step: number;
  error_message: string | null;
  workspace_status?: string | null;
  promotion_note?: string | null;
  promoted_at?: string | null;
  created_at: string;
  updated_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  task_subfolder?: string | null;
  latest_attempt?: AttemptFacts | null;
}

export interface TaskExecutionChangeSet {
  schema: string;
  project_id: number;
  task_id: number;
  task_execution_id: number | null;
  snapshot_key: string | null;
  snapshot_path: string | null;
  snapshot_exists: boolean;
  target_path: string | null;
  status?: string | null;
  captured_at: string | null;
  added_files: string[];
  modified_files: string[];
  deleted_files: string[];
  added_count: number;
  modified_count: number;
  deleted_count: number;
  changed_count: number;
  warning_flags: string[];
  disposition?: string | null;
}

export interface TypeCheckError {
  path: string;
  line: number;
  code: number;
  message: string;
}

export interface TypeCheckRecord {
  status: 'passed' | 'older_errors_only' | 'new_errors' | 'not_established';
  version: string | null;
  new_errors: TypeCheckError[];
  new_count: number;
  changed_errors: TypeCheckError[];
  changed_count: number;
  older_errors: TypeCheckError[];
  older_count: number;
  resolved_count: number;
  changed_configuration?: string[];
  incomplete?: { causes: string[]; message: string };
  earlier_not_known?: TypeCheckError[];
}

export interface ChangeSetReviewDecision {
  outcome?: string;
  workspace_review_policy: string;
  held_for_review: boolean;
  reason: string | null;
  changed_count: number;
  warning_flags: string[];
  verification_insufficient?: boolean;
  evaluator_pending?: boolean;
  task_behavior_verification?: {
    status?: string | null;
    task_specific?: boolean;
    model_declared?: boolean;
    limitation?: string | null;
    verification_command_quality?: string | null;
    executed_commands?: string[];
    checks_not_executed?: string[];
    files_without_check?: string[];
    type_check?: TypeCheckRecord;
    failures_before_task?: {
      count: number;
      tests: string[];
      missing?: string[];
      may_be_affected?: string[];
    };
    new_failures?: string[];
    tests_no_longer_run?: string[];
    tests_without_module?: { tests: string[]; missing: string[] };
    earlier_failures?: {
      attempts: { task_execution_id: number; candidate_identity: string; tests: string[] }[];
      pass_now: string[];
      still_fail: string[];
      not_known: string[];
      unnamed?: { files: string[]; run_again: boolean };
    };
    not_named?: Record<string, number>;
    incomplete_run?: { how: string; running: string; original_passes: boolean };
    original_test_versions?: {
      status: 'pass' | 'conflict' | 'not_established';
      files: string[];
      tests?: string[];
    };
    reviewer_request?: string;
    unsteady_tests?: string[];
    own_failing_tests?: string[];
    own_failure_report?: string;
    changed_test_support?: { status: 'hidden' | 'not_established'; paths: string[]; tests: string[] };
    retired_tests?: string[];
    changed_original_tests?: string[];
    untested_changes?:
      | { status: 'not_established'; cause: string }
      | {
          status?: undefined;
          changed_statements: number;
          untested_statements: number;
          places: { path: string; line: number; last_line: number; text: string }[];
          place_count: number;
        };
    generated_test_baseline?: {
      status: 'fails_on_baseline' | 'passes_on_baseline' | 'not_established';
      generated_tests?: string[];
      detecting_tests?: string[];
      cause?: string;
    } | null;
    step_verification_results?: {
      step_number: number;
      status: string;
    }[];
  } | null;
}

export interface ChangeSetDiffFileSide {
  status: string;
  sha256: string | null;
  source?: string | null;
}

export interface ChangeSetDiffFile {
  path: string;
  change: 'added' | 'modified' | 'deleted';
  before: ChangeSetDiffFileSide | null;
  candidate: ChangeSetDiffFileSide | null;
  diff: string | null;
  limitation: string | null;
}

export interface ChangeSetDiffResponse {
  task_id: number;
  task_execution_id: number;
  change_set_id: number | null;
  disposition: string | null;
  identity: {
    verified: boolean;
    refusal: string | null;
    candidate_delta_identity?: string | null;
    authority_identity?: string | null;
  };
  status: 'complete' | 'incomplete';
  files: ChangeSetDiffFile[];
  files_omitted: number;
  limits: { max_files: number; max_file_bytes: number; max_diff_chars: number };
  /** The complete deletion scope, never truncated with the content preview. */
  deletion_scope?: { deleted_files: string[]; count: number; complete: boolean };
}

export interface DeletionConfirmation {
  candidate_delta_identity: string;
  deleted_files: string[];
}

export interface TaskExecutionChangeSetResponse {
  task_id: number;
  task_execution_id: number | null;
  change_set: TaskExecutionChangeSet;
  review_decision?: ChangeSetReviewDecision;
  /** Why Accept would be refused for what was recorded; null when it would not. */
  acceptance_refusal?: string | null;
  recorded_at: string | null;
  /** P50-CORE-20: the project's unresolved publication attempt, if any. */
  publication_unresolved?: Record<string, unknown> | null;
  /** Kept changes of an earlier attempt; every later attempt changed nothing. */
  earlier_candidate?: { task_execution_id: number; changed_count: number } | null;
}

/** What one attempt used and why it ended, as the API derives it. */
export interface AttemptFacts {
  task_execution_id: number;
  status: string;
  backend: string | null;
  model: string | null;
  coding_workflow?: CodingWorkflow | null;
  duration_seconds: number | null;
  model_requests: number | null;
  tokens_in: number | null;
  tokens_out: number | null;
  failure_explanation: string | null;
  failing_tests: { tests: string[]; check_passed_before: boolean } | null;
  stopped_by_user: boolean;
}

export type TaskStatus =
  | "pending"
  | "running"
  | "failed"
  | "done"
  | "cancelled";
export type ExecutionProfile =
  | "full_lifecycle"
  | "execute_only"
  | "test_only"
  | "debug_only"
  | "review_only";

export interface Session {
  id: number;
  project_id: number;
  name: string;
  description: string | null;
  is_active: boolean;
  status: SessionStatus;
  execution_mode: "automatic" | "manual";
  default_execution_profile: ExecutionProfile;
  last_alert_level?: string | null;
  last_alert_message?: string | null;
  last_alert_at?: string | null;
  session_key?: string | null;
  started_at: string | null;
  stopped_at: string | null;
  paused_at: string | null;
  resumed_at: string | null;
  created_at: string;
  updated_at: string | null;
  // Instance tracking for preventing ID reuse issues
  instance_id?: string | null;
  deleted_at?: string | null;
  orchestration_state?: OrchestrationState | null;
  model_lane_label?: string | null;
  model_lane_metadata?: {
    label?: string;
    capability_tier?: string;
    backend?: string;
    model_family?: string;
    adaptation_profile?: string;
    reasons?: string[];
  } | null;
}

export interface Plan {
  id: number;
  project_id: number;
  title: string;
  source_brain: string;
  requirement: string;
  markdown: string;
  status: string;
  created_at: string;
  updated_at: string | null;
}

export interface PlannerTaskCandidate {
  title: string;
  description: string | null;
  execution_profile: ExecutionProfile;
  priority: number;
  plan_position?: number | null;
  estimated_effort?: string | null;
  include?: boolean;
  coding_workflow?: CodingWorkflow | null;
}

export type PlanningSessionStatus =
  | "active"
  | "waiting_for_input"
  | "completed"
  | "failed"
  | "cancelled";

export interface PlanningMessage {
  id: number;
  role: "user" | "assistant";
  prompt_id?: string | null;
  content: string;
  metadata_json?: Record<string, unknown> | null;
  created_at: string;
}

export interface PlanningArtifact {
  id: number;
  artifact_type:
    | "requirements"
    | "design"
    | "implementation_plan"
    | "planner_markdown"
    | string;
  filename: string;
  content: string;
  created_at: string;
}

export interface PlanningSessionSummary {
  id: number;
  project_id: number;
  title: string;
  prompt: string;
  status: PlanningSessionStatus;
  source_brain: string;
  current_prompt_id?: string | null;
  finalized_plan_id?: number | null;
  committed_at?: string | null;
  completed_at?: string | null;
  created_at: string;
  updated_at: string | null;
}

export interface PlanningSession extends PlanningSessionSummary {
  last_error?: string | null;
  messages: PlanningMessage[];
  artifacts: PlanningArtifact[];
  tasks_preview: PlannerTaskCandidate[];
  committed_task_ids: number[];
}

export interface PlanningCommitPreview extends PlanningSession {
  plan: Plan | null;
  tasks: Task[];
}

export type SessionStatus =
  | "pending"
  | "running"
  | "paused"
  | "stopped"
  | "completed"
  | "awaiting_input";

export interface OrchestrationState {
  current_phase: string | null;
  terminal_reason: string | null;
  attempt_status?: string | null;
  coordinator: string | null;
  is_terminal: boolean;
  last_transition_at?: string | null;
  /** The product will continue by itself, for example with an automatic retry. */
  continuation_pending?: boolean;
  allowed_actions: string[];
}

export interface InterventionRequest {
  id: number;
  session_id: number;
  task_id: number | null;
  project_id: number;
  intervention_type: "guidance" | "approval" | "information";
  initiated_by: "ai" | "human" | string;
  prompt: string;
  context_snapshot: string | null;
  status: "pending" | "replied" | "approved" | "denied" | "expired";
  operator_reply: string | null;
  operator_id: string | null;
  created_at: string;
  replied_at: string | null;
  expires_at: string | null;
  updated_at: string | null;
}

export interface ExecutionFailureSummary {
  session_id: number;
  summary: string;
  operator_feedback: string | null;
  generated_at: string | null;
  feedback_at: string | null;
  replan_planning_session_id: number | null;
  replan_planning_session_status?: string | null;
  replan_planning_session_title?: string | null;
  diagnostics?: FailureDiagnostics | null;
  message?: string;
}

export interface FailureDiagnostics {
  reason?: string;
  boundary?: string;
  failure_boundary?: string;
  failure_class?: string;
  operation?: string;
  op?: string;
  op_name?: string;
  structured_op?: string;
  target_path?: string;
  path?: string;
  outcome?: string;
  applied?: boolean;
  already_applied?: boolean;
  regex_fallback_applied?: boolean;
  workspace_guard_blocked?: boolean;
  ops?: Array<Record<string, unknown>>;
  operations?: Array<Record<string, unknown>>;
  replacement_ops?: Array<Record<string, unknown>>;
  failed_ops?: Array<Record<string, unknown>>;
  failed_op?: Record<string, unknown>;
  contract_violation_type?: string;
  validation_reasons?: string[];
  contract_violations?: string[];
  semantic_violation_codes?: string[];
  brittle_command_subcodes?: string[];
  brittle_command_step_details?: Record<string, string[]>;
  brittle_command_step_command_lengths?: Record<string, number[]>;
  max_command_length?: number;
  command_total_chars?: number;
  heredoc_command_count?: number;
  weak_verification_steps?: number[];
  missing_verification_steps?: number[];
  log_id?: number;
  level?: string;
  message?: string;
  created_at?: string | null;
  task_id?: number | null;
  task_execution_id?: number | null;
}

export interface LogEntry {
  id: number;
  session_id: number | null;
  task_id: number | null;
  level: string;
  message: string;
  log_metadata: string | null;
  created_at: string;
  // Instance tracking for preventing ID reuse issues
  session_instance_id?: string | null;
}

export interface User {
  id: number;
  email: string;
  name?: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string | null;
}

// Checkpoint Types
export interface Checkpoint {
  name: string;
  created_at: string | null;
  step_index?: number;
  completed_steps?: number;
  progress_score?: number;
  recommended?: boolean;
  resumable?: boolean;
  resume_reason?: string | null;
  restore_fidelity?: {
    score: number;
    status: "high" | "medium" | "low";
    summary: string;
    present_signals: string[];
    warnings: string[];
  };
}

export interface FailureEnvelopeSummary {
  schema_version: number;
  event_id?: string | null;
  event_type?: string | null;
  timestamp?: string | null;
  phase?: string | null;
  step_index?: number | null;
  model_id?: string | null;
  root_cause?: string | null;
  stderr_preview?: string | null;
  output_preview?: string | null;
  task_id?: number | null;
  task_title?: string | null;
}

export interface ReasoningArtifact {
  schema_version: number;
  intent: string;
  workspace_facts: string[];
  planned_actions: string[];
  verification_plan: string[];
}

export interface CheckpointInspection {
  session_id: number;
  checkpoint_name: string;
  created_at: string | null;
  current_step_index?: number;
  summary: {
    plan_step_count: number;
    completed_step_count: number;
    execution_result_count: number;
    status?: string | null;
    relaxed_mode: boolean;
    completion_repair_attempts: number;
  };
  context: {
    project_name?: string | null;
    task_subfolder?: string | null;
    project_dir_override?: string | null;
  };
  latest_validation?: Record<string, unknown> | null;
  latest_plan_validation?: Record<string, unknown> | null;
  latest_completion_validation?: Record<string, unknown> | null;
  runtime_metadata?: {
    backend: string;
    model_family: string;
    policy_profile: string;
    adaptation_profile: string;
    derived_from_current_settings: boolean;
  };
  reasoning_artifact?: ReasoningArtifact | null;
  validation_verdicts?: {
    latest_status?: string | null;
    plan_status?: string | null;
    completion_status?: string | null;
  };
  replay_source?: {
    requested_checkpoint_name?: string | null;
    resolved_checkpoint_name?: string | null;
    mode: string;
  };
  resume_readiness?: {
    resumable: boolean;
    resume_reason: string;
  };
  restore_fidelity?: {
    score: number;
    status: "high" | "medium" | "low";
    summary: string;
    present_signals: string[];
    warnings: string[];
  };
  dispatch_watchdog?: SessionDispatchWatchdogResponse | null;
  latest_failure?: FailureEnvelopeSummary | null;
  failure_history_preview?: FailureEnvelopeSummary[];
  validation_history: Record<string, unknown>[];
  plan_preview: Array<Record<string, unknown>>;
  step_results_preview: Array<Record<string, unknown>>;
}

export interface OrchestrationEvent {
  event_id?: string;
  timestamp: string;
  event_type: string;
  session_id: number;
  task_id: number;
  parent_event_id?: string | null;
  details: Record<string, unknown>;
}

export type SessionDecisionPhase =
  | "planning"
  | "validation"
  | "execution"
  | "failure"
  | "completion"
  | "system";

export type SessionDecisionSeverity = "info" | "warning" | "error" | string;

export interface SessionDecisionEvent {
  id: string;
  session_id: number;
  task_id: number | null;
  timestamp: string;
  phase: SessionDecisionPhase;
  event_type: string;
  decision_type: string;
  title: string;
  summary: string;
  status: string;
  severity: SessionDecisionSeverity;
  source: string;
  parent_event_id?: string | null;
  related_event_ids: string[];
  knowledge_usage_ids: string[];
  intervention_id?: number | null;
  details: Record<string, unknown>;
}

export interface SessionDecisionTimelineResponse {
  session_id: number;
  events: SessionDecisionEvent[];
  counts: Record<string, number>;
  truncated: boolean;
  limit: number;
}

export interface SessionStateDiffResponse {
  session_id: number;
  task_id: number | null;
  from_checkpoint: number | null;
  to_checkpoint: number | null;
  from_snapshot: Record<string, unknown> | null;
  to_snapshot: Record<string, unknown> | null;
  available?: boolean;
  delta: {
    current_step_index: { from: number; to: number; change: number };
    retry_budget_remaining: { from: number; to: number; change: number };
    completion_repair_attempts: { from: number; to: number; change: number };
    status: { from?: string | null; to?: string | null };
    plan_step_count: { from: number; to: number; change: number };
    validation_verdicts: {
      from_count: number;
      to_count: number;
      new_entries: Array<Record<string, unknown>>;
    };
    files_touched: {
      from_count: number;
      to_count: number;
      added: string[];
      removed: string[];
    };
    prompt_byte_estimate: { from: number; to: number; change: number };
    workspace_hash_changed: boolean;
  } | null;
}

export interface ReplayDeterminism {
  level: "strong" | "bounded" | "degraded" | "failed" | string;
  artifact_gaps: number;
  workspace_reconstructable: boolean;
  notes: string[];
}

export interface SessionReplayResponse {
  reducer_version: string;
  compatibility_version: string;
  session_id: number;
  task_id: number;
  boundary: Record<string, unknown>;
  state: {
    phase?: string | null;
    status?: string | null;
    current_step_index?: number | null;
    retry_count?: number | null;
    repair_count?: number | null;
    latest_checkpoint_name?: string | null;
    latest_failure_event_id?: string | null;
    workspace_evidence_status?: string | null;
    [key: string]: unknown;
  };
  field_classification?: {
    authoritative: string[];
    artifacts: string[];
  };
  integrity: {
    confidence: "high" | "medium" | "low" | "failed" | string;
    event_count_read: number;
    event_count_applied: number;
    malformed_line_count: number;
    unknown_event_types: string[];
    finding_count?: number;
    findings: Array<Record<string, unknown>>;
  };
  determinism: ReplayDeterminism;
  drift_findings: Array<Record<string, unknown>>;
  workspace_evidence: {
    status: string;
    [key: string]: unknown;
  };
  checkpoint_comparison?: Record<string, unknown> | null;
}

export interface SessionDivergenceCompareResponse {
  session_id: number;
  project_id: number;
  current: {
    session_id: number;
    session_name: string;
    status: string;
    created_at?: string | null;
    task_count: number;
    event_count: number;
    retry_count: number;
    tool_failure_count: number;
    intent_gap_count: number;
    divergence_count: number;
    divergence_reasons: string[];
    validation_statuses: string[];
    min_health_score?: number | null;
    anomaly_tags: string[];
  };
  matches: Array<{
    session_id: number;
    session_name: string;
    status: string;
    created_at?: string | null;
    retry_count: number;
    tool_failure_count: number;
    intent_gap_count: number;
    divergence_count: number;
    divergence_reasons: string[];
    anomaly_tags: string[];
    similarity_score: number;
    shared_tags: string[];
  }>;
}

export interface SessionDispatchWatchdogTask {
  task_id: number;
  task_title: string;
  dispatch_state: "queued" | "claimed" | "rejected" | "unknown";
  queued_at?: string | null;
  claimed_at?: string | null;
  rejected_at?: string | null;
  queue_age_seconds?: number | null;
  queue_latency_seconds?: number | null;
  queued_event_id?: string | null;
  claim_event_id?: string | null;
  reject_event_id?: string | null;
  stale: boolean;
  failure_root_cause?: string | null;
  latest_failure?: FailureEnvelopeSummary | null;
}

export interface SessionDispatchWatchdogResponse {
  session_id: number;
  sla_seconds: number;
  stale_task_count: number;
  has_stale_dispatches: boolean;
  latest_failure?: FailureEnvelopeSummary | null;
  failure_history_preview?: FailureEnvelopeSummary[];
  tasks: SessionDispatchWatchdogTask[];
  stale_tasks: SessionDispatchWatchdogTask[];
}

export interface BackendDescriptor {
  name: string;
  display_name: string;
  implementation: string;
  default_model_family: string;
  implemented: boolean;
  available: boolean;
  capabilities: Record<string, boolean | number | string | null>;
  config: {
    auth_mode: string;
    transport_mode: string;
    required_env_vars: string[];
    supported_prompt_format: string;
    streaming_mode: string;
    adaptation_profiles: string[];
  };
  health: {
    available: boolean;
    ready: boolean;
    status: string;
    errors: string[];
    warnings: string[];
  };
}

export interface PolicyProfile {
  name: string;
  display_name: string;
  description: string;
  validation_severity: string;
  completion_repair_budget: number;
  workspace_restore_mode: string;
  effects?: {
    planning_mode: string;
    validation_severity: string;
    completion_repair_budget: number;
    retry_mode: string;
    workspace_restore_mode: string;
    restore_behavior_label: string;
  };
}

export interface AppSettings {
  account: {
    email: string;
    name?: string | null;
  };
  system: {
    workspace_root: string;
    mobile_base_url: string;
    mobile_api_key_configured: boolean;
    mobile_api_key_preview?: string | null;
    mobile_api_key_source?: string | null;
    openclaw_gateway_url: string;
    agent_backend: string;
    agent_model_family: string;
    planning_model_family: string;
    agent_adaptation_profile: string;
    backend_capabilities: Record<string, boolean | number | string | null>;
    backend_health: {
      available: boolean;
      ready: boolean;
      status: string;
      errors: string[];
      warnings: string[];
    };
    supported_backends: BackendDescriptor[];
    orchestration_policy_profile: string;
    workspace_review_policy:
      | "auto_publish_all"
      | "hold_nontrivial"
      | "hold_all"
      | string;
    available_policy_profiles: PolicyProfile[];
    available_adaptation_profiles: Array<{
      name: string;
      display_name: string;
      backend: string;
      model_family: string;
      prompt_format: string;
      description: string;
    }>;
    runtime_roles: Array<{
      label: string;
      backend: string | null;
      model: string | null;
      configured: boolean;
      problem: string | null;
    }>;
    generated_code_execution: {
      status: 'configured' | 'unavailable' | 'disabled';
      action: string;
      evidence?: { last_observed_execution: { observed_at: string | null } | null };
    };
  };
}

export interface ModelServerCheck {
  label: string;
  status:
    | 'model_offered'
    | 'model_missing'
    | 'models_unknown'
    | 'key_refused'
    | 'unreachable'
    | 'not_checked'
    | 'not_configured';
}

export interface Page<T> {
  items: T[];
  page: number;
  per_page: number;
  total: number;
  total_pages: number;
  has_next: boolean;
  has_previous: boolean;
}

export interface DashboardAttention {
  pending_interventions: Array<{
    id: number;
    session_id: number;
    task_id: number | null;
    project_id: number;
    project_name: string;
    intervention_type: string;
    initiated_by: string;
    prompt: string;
    status: string;
    created_at: string | null;
    expires_at: string | null;
  }>;
  sessions_needing_attention: number;
  tasks_pending_review: number;
  running_sessions: number;
  active_sessions: number;
  total_projects: number;
  total_tasks: number;
  completed_tasks: number;
}

export interface SessionFilters {
  status?: string;
  is_active?: boolean;
  project_id?: number;
  skip?: number;
  limit?: number;
  // Pagination (Phase 15E-2+)
  page?: number;
  per_page?: number;
  needs_attention?: boolean;
  search?: string;
  order_by?: string;
  order_dir?: string;
  created_after?: string;
  created_before?: string;
}

export interface TaskFilters {
  status?: TaskStatus;
  project_id?: number;
  search?: string;
  // Pagination (Phase 15E-2+)
  page?: number;
  per_page?: number;
  needs_review?: boolean;
  workspace_status?: string;
  order_by?: string;
  order_dir?: string;
}

export type Log = LogEntry;
export interface KnowledgeUsageEntry {
  knowledge_item_id: string;
  title: string;
  knowledge_type: string;
  confidence_avg: number;
  confidence_max: number;
  retrieval_reason: string;
  used_in_prompt: boolean;
  usage_count: number;
  first_used_at: string | null;
  last_used_at: string | null;
}

export interface KnowledgeUsageResponse {
  session_id: number;
  phases: Record<string, KnowledgeUsageEntry[]>;
}

export interface RecoveryTaskInfo {
  task_id: number;
  title: string;
  status: 'completed' | 'failed' | 'not_started' | 'running';
  files_changed: string[];
  repair_attempts: number;
  committed: boolean;
  changes_kept?: boolean;
  /** It ran, but a Stop, a Pause or an interruption ended it. */
  ended_early?: boolean;
  failure_explanation?: string | null;
  validation_evidence?: ValidationEvidence | null;
  model_lane_limitation?: string | null;
  failure_cause_bucket?: string | null;
}

export interface IntegrityFinding {
  code: string;
  message: string;
  path?: string | null;
  line?: number | null;
  severity?: string;
  confidence?: string;
}

export interface ValidationEvidence {
  command_quality?: string | null;
  command_quality_by_step?: Array<Record<string, unknown>>;
  integrity_findings?: IntegrityFinding[];
  promotion_blockers?: string[];
  semantic_violation_codes?: string[];
  requires_independent_evidence?: boolean;
  verification_insufficient?: boolean;
}

export interface RecoveryAction {
  label: string;
  action: string;
  task_id: number | null;
  variant: 'primary' | 'secondary' | 'danger';
  requires_stronger_lane?: boolean;
}

export interface SessionRecoveryContext {
  session_id: number;
  session_name: string;
  session_status: string;
  stop_reasons: string[];
  stop_category: string;
  last_checkpoint_id: string | null;
  last_checkpoint_age_minutes: number | null;
  branch: string | null;
  tasks: RecoveryTaskInfo[];
  tasks_total: number;
  tasks_completed: number;
  tasks_failed: number;
  tasks_not_started: number;
  preserved: {
    completed_tasks_checkpointed: boolean;
    conversation_history_resumable: boolean;
    failed_task_rolled_back: boolean;
    failed_task_changes_kept?: boolean;
    remaining_plan_intact: boolean;
  };
  recommended_actions: RecoveryAction[];
  validation_evidence?: ValidationEvidence | null;
  source_note: string;
  model_lane_label?: string | null;
  model_lane_capability_tier?: string | null;
  stronger_lane_available?: boolean;
  stronger_lane?: {
    configured: boolean;
    available: boolean;
    backend: string | null;
    label: string;
    capability_traits: Record<string, unknown>;
    reasons: string[];
  };
  model_lane_rerun_payload?: Record<string, unknown> | null;
}

export interface SessionNarrativeTimelineEvent {
  id: string;
  at: string | null;
  phase: string;
  kind: 'milestone' | 'success' | 'warning' | 'failure' | 'checkpoint' | 'repair' | string;
  title: string;
  detail: string | null;
  task_id: number | null;
  token_cost: number | null;
  cause: string | null;
  metadata: Record<string, unknown>;
}

export interface SessionNarrativeTimelinePhase {
  phase: string;
  title: string;
  event_count: number;
  events: SessionNarrativeTimelineEvent[];
}

export interface SessionNarrativeTimeline {
  session_id: number;
  session_status: string;
  generated_at: string;
  phases: SessionNarrativeTimelinePhase[];
  event_count: number;
  source_note: string;
}

export interface SessionDigest {
  session_id: number;
  session_name: string;
  session_status: string;
  generated_at: string;
  summary: string;
  tasks_total: number;
  tasks_completed: number;
  tasks_failed: number;
  changed_files: string[];
  why_stopped: string;
  preserved: {
    completed_tasks_checkpointed: boolean;
    conversation_history_resumable: boolean;
    failed_task_rolled_back: boolean;
    failed_task_changes_kept?: boolean;
    remaining_plan_intact: boolean;
  };
  last_checkpoint_id: string | null;
  last_checkpoint_age_minutes: number | null;
  next_actions: string[];
  validation_evidence?: ValidationEvidence | null;
  command_quality?: string | null;
  integrity_findings?: IntegrityFinding[];
  verification_insufficient?: boolean;
  enriched?: boolean;
  enriched_text?: string | null;
  enrichment_error?: string | null;
  state_hash?: string | null;
}

// Human Guidance types (HG-P4a)
export interface HumanGuidanceEntry {
  id: number;
  project_id: number | null;
  session_id: number | null;
  task_id: number | null;
  scope: string;
  message: string;
  status: string;
  priority: number;
  created_at: string | null;
  updated_at: string | null;
  expires_at: string | null;
  created_by: string | null;
  revision: number;
  backend_targets: string[];
  model_targets: string[];
  purpose_targets: string[];
}

export interface HumanGuidanceActivation {
  id: number | null;
  scope: string | null;
  project_id: number | null;
  session_id: number | null;
  table_enabled: boolean;
  persistence_enabled: boolean;
  render_enabled: boolean;
  injection_enabled: boolean;
  conflict_detection_enabled: boolean;
  status: string;
  enabled_by: string | null;
  disabled_at: string | null;
  disabled_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface HumanGuidanceReadiness {
  project_id: number;
  session_id: number | null;
  requested: HumanGuidanceActivation | null;
  effective: HumanGuidanceActivation | null;
  runtime_effective: (HumanGuidanceActivation & { mode: string }) | null;
  global_flags: Record<string, boolean>;
  guidance_statistics: {
    active_guidance: number;
    selected_guidance: number;
    trimmed_guidance: number;
  };
  backend_statistics: {
    backend: string;
    model_family: string;
    matching_guidance: number;
    filtered_guidance: number;
  };
  purpose_statistics: {
    all: number;
    planning: number;
    execution: number;
    repair: number;
    validation: number;
  };
  ready: boolean;
  blocking_reasons: string[];
}

export interface HumanGuidanceConflict {
  id: number | null;
  guidance_id: number | null;
  guidance_message: string;
  task_id: number | null;
  task_title: string;
  conflict_excerpt: string;
  conflict_patterns: string[];
  severity: string;
  status: string;
  detected_at: string | null;
  resolved: boolean;
}

// Analytics types — Phase 15B-1

export interface OperationalWindow {
  session_success_rate: number | null;
  first_attempt_success_rate: number | null;
  failure_category_distribution: Record<string, number>;
  sessions_started: number;
  sessions_completed: number;
  sessions_failed: number;
}

export interface OperationalAnalytics {
  windows: { '7d': OperationalWindow; '30d': OperationalWindow; all_time: OperationalWindow };
  generated_at: string;
  metrics_version: number;
}

export interface FailureWindow {
  recovery_attempts: number;
  recovery_successes: number;
  recovery_failures: number;
  recovery_success_rate: number | null;
  budget_exhaustion_count: number;
  churn_guard_activations: number;
  failure_category_distribution: Record<string, number>;
  failure_category_recovery: Record<string, unknown>;
}

export interface FailureAnalytics {
  windows: { '7d': FailureWindow; '30d': FailureWindow; all_time: FailureWindow };
  generated_at: string;
  metrics_version: number;
}

export interface KnowledgeItem {
  knowledge_item_id: string;
  title: string | null;
  retrieval_count: number;
  used_in_prompt_count: number;
  hit_rate: number | null;
  effectiveness_rate: number | null;
  avg_confidence: number | null;
}

export interface KnowledgeLowEffItem {
  knowledge_item_id: string;
  title: string | null;
  retrieval_count: number;
  used_in_prompt_count: number;
  effectiveness_rate: number;
  avg_confidence: number | null;
}

export interface KnowledgeWindow {
  retrieval_count: number;
  used_in_prompt_count: number;
  knowledge_hit_rate: number | null;
  effectiveness_rate: number | null;
  phase_utilization: Record<string, number>;
  top_items: KnowledgeItem[];
  low_effectiveness_items: KnowledgeLowEffItem[];
}

export interface KnowledgeAnalytics {
  windows: { '7d': KnowledgeWindow; '30d': KnowledgeWindow; all_time: KnowledgeWindow };
  generated_at: string;
  metrics_version: number;
}

export interface ExecutionWindow {
  execution_count: number;
  mean_execution_duration_seconds: number | null;
  queue_latency_p50_seconds: number | null;
  queue_latency_p95_seconds: number | null;
  tokens_in_total: number;
  tokens_out_total: number;
  backend_distribution: Record<string, number>;
  phase_duration_seconds: Record<string, { count: number; mean_seconds: number }>;
}

export interface ExecutionAnalytics {
  windows: { '7d': ExecutionWindow; '30d': ExecutionWindow; all_time: ExecutionWindow };
  generated_at: string;
  metrics_version: number;
}

export interface OperatorWindow {
  intervention_requests: number;
  intervention_responses: number;
  intervention_response_rate: number | null;
  mean_response_seconds: number | null;
  median_response_seconds: number | null;
  sessions_with_intervention: number;
  sessions_without_intervention: number;
  autonomy_rate: number | null;
  pause_count: number;
  resume_count: number;
  stop_count: number;
  intervention_type_distribution: Record<string, number>;
  phase_intervention_distribution: Record<string, number>;
}

export interface OperatorAnalytics {
  windows: { '7d': OperatorWindow; '30d': OperatorWindow; all_time: OperatorWindow };
  generated_at: string;
  metrics_version: number;
}

export interface DecisionRecoveryStrategy {
  repair_type: string;
  attempts: number;
  successes: number;
  success_rate: number | null;
  affected_project_ids?: number[];
  affected_session_ids?: number[];
}

export interface DecisionRepeatedFailure {
  failure_signature: string;
  occurrences: number;
  projects: number;
  sessions: number;
  affected_project_ids?: number[];
  affected_session_ids?: number[];
}

export interface DecisionKnowledgeEffectiveness {
  knowledge_item_id: string;
  title: string | null;
  retrievals: number;
  success_contribution: number;
  confidence: number | null;
  effectiveness: number | null;
  score: number;
  affected_project_ids?: number[];
  affected_session_ids?: number[];
}

export interface DecisionCoordinatorReliability {
  coordinator: string;
  invocations: number;
  failures: number;
  recovery_rate: number | null;
  average_duration_seconds: number | null;
  affected_project_ids?: number[];
  affected_session_ids?: number[];
}

export interface DecisionProjectReliability {
  project_id: number;
  project_name: string;
  session_success_rate: number | null;
  intervention_rate: number | null;
  autonomy_rate: number | null;
  recovery_rate: number | null;
  repair_churn: number;
  terminal_sessions?: number;
  affected_project_ids?: number[];
  affected_session_ids?: number[];
}

export interface DecisionEvidence {
  sample_size: number;
  affected_projects: number[];
  affected_sessions: number[];
  supporting_metrics: Record<string, unknown>;
}

export interface DecisionImprovementOpportunity {
  kind: 'knowledge' | 'coordinator' | 'project' | 'failure_signature' | string;
  target: string;
  knowledge_item_id?: string | null;
  metric_label: string;
  metric_value: number | null;
  confidence: number;
  recommendation: string;
  rationale: string;
  severity: 'high' | 'medium' | 'low' | string;
  evidence: DecisionEvidence;
}

export interface DecisionWindow {
  successful_recovery_strategies: DecisionRecoveryStrategy[];
  repeated_failures: DecisionRepeatedFailure[];
  knowledge_effectiveness: DecisionKnowledgeEffectiveness[];
  coordinator_reliability: DecisionCoordinatorReliability[];
  project_reliability: DecisionProjectReliability[];
  improvement_opportunities: DecisionImprovementOpportunity[];
}

export interface DecisionAnalytics {
  windows: { '7d': DecisionWindow; '30d': DecisionWindow; all_time: DecisionWindow };
  generated_at: string;
  metrics_version: number;
}

export type AnalyticsWindow = '7d' | '30d' | 'all_time';

export interface HumanGuidanceRendered {
  project_id: number;
  rendered_chars: number;
  max_chars: number;
  trimmed: boolean;
  selected_count: number;
  trimmed_count: number;
  selected_ids: number[];
  trimmed_ids: number[];
  selection_metadata: Record<string, unknown>;
  block: string;
  backend: string;
  model_family: string;
  purpose: string;
  filtered_backend_ids: number[];
  filtered_target_ids: number[];
  filtered_purpose_ids: number[];
}

// Knowledge Library (Phase 16A / 16B)

export interface KnowledgeLibraryItem {
  id: string;
  title: string;
  content: string;
  source_path: string | null;
  knowledge_type: string;
  tags: unknown[] | null;
  project_scope: string | null;
  applies_to: unknown[] | null;
  failure_signature: string | null;
  tool_name: string | null;
  priority: number;
  is_active: boolean;
  version: number;
  checksum: string;
  created_at: string | null;
  updated_at: string | null;
  sync_status: 'synced' | 'dirty' | 'syncing' | 'failed';
  sync_required_at: string | null;
  last_synced_at: string | null;
  last_sync_error: string | null;
}

export interface KnowledgeLibraryPage {
  items: KnowledgeLibraryItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface KnowledgeUsageSummary {
  knowledge_item_id: string;
  retrieval_count: number;
  used_in_prompt_count: number;
  effective_count: number;
  knowledge_hit_rate: number | null;
  effectiveness_rate: number | null;
  avg_confidence: number | null;
  phase_distribution: Record<string, number>;
  recent_sessions: number[];
  recent_tasks: number[];
}

export interface KnowledgeRevision {
  id: number;
  knowledge_item_id: string;
  version: number;
  previous_version: number;
  changed_fields: string[];
  before_snapshot: Record<string, unknown>;
  after_snapshot: Record<string, unknown>;
  change_reason: string | null;
  created_by: string | null;
  created_at: string | null;
}

export interface KnowledgeLifecycleEvent {
  id: number;
  knowledge_item_id: string;
  event_type: string;
  payload: unknown | null;
  actor: string | null;
  reason: string | null;
  created_at: string | null;
}

export interface KnowledgeRevisionsPage {
  items: KnowledgeRevision[];
  total: number;
  page: number;
  page_size: number;
}

export interface KnowledgeEventsPage {
  items: KnowledgeLifecycleEvent[];
  total: number;
  page: number;
  page_size: number;
}

export interface KnowledgeUsageLogEntry {
  id: string;
  session_id: number;
  task_id: number | null;
  trigger_phase: string;
  retrieval_reason: string;
  retrieval_query: string | null;
  confidence: number;
  rank: number;
  used_in_prompt: boolean;
  was_effective: boolean | null;
  created_at: string | null;
}

export interface KnowledgeUsageLogPage {
  items: KnowledgeUsageLogEntry[];
  total: number;
  page: number;
  page_size: number;
}

export interface KnowledgeUpdatePayload {
  title?: string;
  content?: string;
  knowledge_type?: string;
  tags?: string[];
  priority?: number;
  applies_to?: string[];
  tool_name?: string | null;
  failure_signature?: string | null;
  reason: string;
}
