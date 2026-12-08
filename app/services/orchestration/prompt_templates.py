"""LLM Prompt Templates

Standardized prompt templates for OpenClaw LLM interactions.
Templates are designed for AI development agent tasks.

Architecture:
- Orchestration follows a strict state machine:
  PLANNING → EXECUTING (step-by-step) → DEBUGGING (on failure) → PLAN_REVISION (if needed) → DONE
- Key design principles:
  - Planning and execution are always separate LLM calls
  - Execution is step-gated (one step per call, not bulk)
  - Debugging receives full attempt history, not just the latest error
  - Plan revision preserves completed steps and only rewrites remaining ones
  - Every step has a machine-runnable verification command and rollback command
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Any, Optional, List
from datetime import UTC, datetime
from enum import Enum
from app.services.orchestration.operations.file_ops_contract import (
    render_supported_file_ops,
)
from app.services.orchestration.planning.prompt_contracts import (
    C2_PLAN_COMMANDS_RULE,
    C2_VALID_MINIMAL_JSON_EXAMPLE,
    render_final_verification_rule,
    render_operator_guidance_precedence,
    render_required_test_work,
    render_operation_choice_contract,
    render_source_edit_decision_contract,
    render_verification_contract,
    route_admits_command_inspection,
)
from app.services.workspace.control_state_paths import (
    ControlStateLocation,
    resolve_project_control_root,
)
from app.services.workspace.system_settings import get_effective_workspace_root
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
    render_planner_workspace_identity,
)

# ---------------------------------------------------------------------------
# Workspace constants
# ---------------------------------------------------------------------------

#: Root directory where ALL OpenClaw projects live.
#: Resolved once at import time so every part of the codebase agrees on the path.
OPENCLAW_WORKSPACE_ROOT: Path = (
    Path(os.environ.get("OPENCLAW_WORKSPACE", "~/.openclaw/workspace/vault/projects/"))
    .expanduser()
    .resolve()
)


# ---------------------------------------------------------------------------
# Orchestration State
# ---------------------------------------------------------------------------


class OrchestrationStatus(str, Enum):
    """Orchestration phases"""

    PLANNING = "planning"
    EXECUTING = "executing"
    DEBUGGING = "debugging"
    REVISING_PLAN = "revising_plan"
    SUMMARIZING = "summarizing"
    DONE = "done"
    ABORTED = "aborted"


@dataclass
class StepResult:
    """Result of executing a single step"""

    step_number: int
    status: str  # "success" | "failed"
    output: str = ""
    verification_output: str = ""
    files_changed: List[str] = field(default_factory=list)
    error_message: str = ""
    attempt: int = 1
    verification_evidence_ref: Optional[str] = None
    # Execution provenance for bounded repair decisions. Older checkpoints
    # leave these unset and therefore cannot authorize generated-test repair.
    created_files: List[str] = field(default_factory=list)
    task_execution_id: Optional[int] = None
    workspace_identity: Optional[str] = None
    accepted_plan_identity: Optional[str] = None


@dataclass
class OrchestrationState:
    """
    Carries all context through the full plan → execute → debug → revise cycle.
    Pass this into every PromptTemplates builder so the LLM always has full history.

    Workspace layout (new architecture):
    ~/.openclaw/workspace/vault/projects/
      <project_name>/                    ← project workspace
        task_{task_id}/                  ← task-specific subfolder
          ...source files...
          .agent/
            session_<id>.json            ← session manifest
    """

    session_id: str
    task_description: str
    project_name: str = ""  # project slug, no spaces
    project_context: str = ""
    task_id: Optional[int] = None  # For generating task subfolder
    # Durable Project.id. Identity of Orchestrator-owned control state; never
    # derived from project_name or from any workspace path.
    project_id: Optional[int] = None
    intent_mode: str = "default"
    planner_contract: Optional[Dict[str, Any]] = None
    plan: List[Dict[str, Any]] = field(default_factory=list)
    current_step_index: int = 0
    execution_results: List[StepResult] = field(default_factory=list)
    debug_attempts: List[Dict[str, Any]] = field(
        default_factory=list
    )  # per-step retry history
    changed_files: List[str] = field(default_factory=list)
    reasoning_artifact: Optional[Dict[str, Any]] = None
    validation_history: List[Dict[str, Any]] = field(default_factory=list)
    phase_history: List[Dict[str, Any]] = field(default_factory=list)
    last_plan_validation: Optional[Dict[str, Any]] = None
    last_completion_validation: Optional[Dict[str, Any]] = None
    relaxed_mode: bool = False
    completion_repair_attempts: int = 0
    debug_repair_task_execution_ids: List[int] = field(default_factory=list)
    # Phase 13B: bounded execution recovery budget and repeated-failure tracking.
    execution_recovery_attempts: int = 0
    execution_recovery_signature_hashes: List[str] = field(default_factory=list)
    status: OrchestrationStatus = OrchestrationStatus.PLANNING
    abort_reason: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    # Optional: Override workspace path (for database-configured paths)
    _workspace_path_override: Optional[str] = None
    # Optional: Override task subfolder
    _task_subfolder_override: Optional[str] = None
    # Optional: Override concrete execution directory (for canonical project runs)
    _project_dir_override: Optional[str] = None
    # Resolved <runtime_root>/control/projects/<project_id>, memoized per state so
    # the runtime-root lookup happens once per run, not once per event append.
    _control_root_cache: Optional[str] = None
    # Artifact-driven Continuation: populated by _inject_project_artifacts_into_context
    # when ARTIFACT_CONTINUATION_ENABLED=True. Injected post-shaping in assemble_planning_prompt.
    artifact_supplement: Optional[str] = None

    # ── Workspace paths ──────────────────────────────────────────────────────

    @property
    def workspace_root(self) -> Path:
        """Absolute path to ~/.openclaw/workspace/vault/projects/ (or $OPENCLAW_WORKSPACE)."""
        return get_effective_workspace_root()

    def _slugify(self, text: str) -> str:
        """
        Convert text to a filesystem-safe slug.
        - Lowercase
        - Replace spaces and special chars with hyphens
        - Remove consecutive hyphens
        - Strip leading/trailing hyphens
        """
        import re

        text = text.lower().strip()
        # Replace any non-alphanumeric char (except hyphens) with hyphen
        text = re.sub(r"[^a-z0-9-]", "-", text)
        # Replace multiple hyphens with single hyphen
        text = re.sub(r"-+", "-", text)
        # Strip leading/trailing hyphens
        text = text.strip("-")
        return text or f"session-{self.session_id}"

    @property
    def project_workspace_path(self) -> Path:
        """
        Absolute path to the project's workspace folder.
        Uses override if set, otherwise uses slugified project name.
        """
        if self._workspace_path_override:
            return Path(self._workspace_path_override)

        slug = (
            self._slugify(self.project_name.strip())
            if self.project_name.strip()
            else f"project-{self.session_id}"
        )
        return self.workspace_root / slug

    @property
    def task_subfolder(self) -> str:
        """
        Get the task subfolder name.
        Format: task_{id} or task_{slugified_name}
        """
        if self._task_subfolder_override:
            return self._task_subfolder_override

        if self.task_id:
            return f"task-{self.task_id}"
        elif self.project_name:
            return f"task-{self._slugify(self.project_name)}"
        else:
            return f"task-{self.session_id}"

    @property
    def project_dir(self) -> Path:
        """
        Absolute path to this task's workspace directory.
        Structure: workspace_root / project_workspace / task_subfolder
        """
        if self._project_dir_override:
            return Path(self._project_dir_override)
        return self.project_workspace_path / self.task_subfolder

    @property
    def control_state_location(self) -> "ControlStateLocation":
        """Durable control-state identity + its current legacy on-disk root.

        Pass this (not ``project_dir``) into control-state producers so the
        owning ``Project.id`` travels with the location.
        """
        if self.project_id is None:
            return ControlStateLocation(legacy_root=self.project_dir)
        if self._control_root_cache is None:
            self._control_root_cache = str(
                resolve_project_control_root(self.project_id)
            )
        return ControlStateLocation(
            legacy_root=self.project_dir,
            project_id=self.project_id,
            control_root=Path(self._control_root_cache),
        )

    @property
    def session_manifest_path(self) -> Path:
        """Path where the session JSON manifest is saved on close."""
        return self.project_dir / ".agent" / f"session_{self.session_id}.json"

    # ── convenience helpers ──────────────────────────────────────────────────

    @property
    def completed_steps(self) -> List[Dict[str, Any]]:
        return self.plan[: self.current_step_index]

    @property
    def current_step(self) -> Optional[Dict[str, Any]]:
        if self.current_step_index < len(self.plan):
            return self.plan[self.current_step_index]
        return None

    @property
    def remaining_steps(self) -> List[Dict[str, Any]]:
        return self.plan[self.current_step_index :]

    def record_success(self, result: StepResult) -> None:
        self.execution_results.append(result)
        self.changed_files.extend(result.files_changed)
        self.debug_attempts.clear()  # reset per-step retry buffer
        self.current_step_index += 1

    def record_failure(self, result: StepResult) -> None:
        self.debug_attempts.append(
            {
                "attempt": result.attempt,
                "error": result.error_message,
                "output": result.output,
            }
        )

    def prior_results_summary(self) -> str:
        if not self.execution_results:
            return "No steps completed yet."
        lines = []
        for r in self.execution_results:
            lines.append(
                f"  Step {r.step_number}: {r.status.upper()} — {r.output[:120]}"
                + (f" | files: {', '.join(r.files_changed)}" if r.files_changed else "")
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Token Estimation Helper
# ---------------------------------------------------------------------------


def estimate_token_count(text: str) -> int:
    """
    Rough token count estimate (1 token ≈ 4 chars for English text).
    This is conservative to avoid context window overflow.
    """
    return max(1, len(text) // 4)


# ---------------------------------------------------------------------------
# Prompt Templates
# ---------------------------------------------------------------------------


def _is_structured_orchestrator_topology(execution_topology: Any) -> bool:
    """True when the resolved topology leaves every mutation to the Orchestrator.

    Compared by value so the prompt layer does not import the agents package
    (which imports orchestration).
    """

    if execution_topology is None:
        return False
    value = getattr(execution_topology, "value", execution_topology)
    return str(value) == "structured_orchestrator_execution"


class PromptTemplates:
    """
    Collection of LLM prompt templates for OpenClaw orchestration.

    Phase templates (call in order):
    1. TASK_PLANNING — one call, produces JSON step plan
    2. STEP_EXECUTION — one call per step
    3. DEBUGGING_TASK — one call per failed attempt
    4. PLAN_REVISION — one call when debugging signals fix_type=revise_plan
    5. TASK_SUMMARY — one call at the end

    Supporting templates:
    CODE_IMPLEMENTATION, CODE_REVIEW, GIT_COMMIT, TESTING_STRATEGY,
    DEPLOYMENT_CHECKLIST, SESSION_CONTEXT, ERROR_RECOVERY,
    TOOL_USAGE_GUIDE, STATUS_REPORT

    Note: All prompts are designed to be concise to avoid context window overflow.
    """

    # ── 1. PLANNING (Concise version) ─────────────────────────────────────────

    # P44-CORE-01-R1: the route-specific TASK_PLANNING slots. The local
    # values are the template's previous text, unchanged.
    TASK_PLANNING_LOCAL_JSON_EXAMPLE = """[
  {
    "description": "Inspect the current workspace",
    "commands": ["rg --files . | sort"],
    "verification": "python -m pytest --version",
    "expected_files": []
  },
  {
    "description": "Create required files",
    "ops": [
      {"op": "write_file", "path": "README.md", "content": "# Project Notes\\n\\nInitial implementation notes.\\n"}
    ],
    "commands": [],
    "verification": "python -c \\"import pathlib; assert pathlib.Path('README.md').exists()\\"",
    "expected_files": ["README.md"]
  },
  {
    "description": "Run verification",
    "commands": ["npm run build"],
    "verification": "npm run build",
    "expected_files": []
  }
]"""

    TASK_PLANNING = """Return ONLY a valid JSON array. First character must be `[`. Last must be `]`.
No prose. No markdown fences. No plan.json. No explanation.

{operator_guidance_precedence}\
**Task:** {task_description}

**Execution Profile:** {execution_profile}

**Context:** {project_context}

**Project Structure Capsule:**
{project_structure_capsule}

**Workspace:**
- Root: {workspace_root}
- Project Workspace (baseline authority): {project_workspace}
- Runtime Workspace (physical execution root): {project_dir}

{workspace_identity_guidance}

**Execution Boundary:**
1. Working directory is already `{project_dir}`; every command runs there.
2. Use relative paths only; no `..`, `~`, absolute paths, or sibling project folders.
3. Execution expands planned file paths under `{project_dir}`.

**Requirements:**
1. Create 3 or 4 sequential steps maximum
2. Each step: atomic, verifiable, rollback-safe
3. Output JSON array only. The first non-whitespace character must be `[` and the last must be `]`
4. Do NOT create documentation files unless the task explicitly asks for them
5. Avoid README files, notes files, summaries, or explanation documents unless required by the task
6. Prefer the smallest workable plan; each step should change one concern only
7. Array order is authoritative; if `step_number` is supplied, Orchestrator normalizes it to the positional sequence before execution
8. Required keys, with no extra keys except optional `step_number`, `rollback`, and `ops`: description, commands, verification, expected_files
9. `commands` must be a JSON array of strings; it may be empty when `ops` contains deterministic file operations
10. `verification` must always be present and must be one shell string or null
11. If supplied, `rollback` must be one shell string or null; workspace snapshots own restoration
12. `expected_files` must always be present and must be a JSON array of relative path strings (or [])
13. Optional `ops` may contain these operations with relative `path` values and required string fields: {supported_file_ops}
14. {operation_choice_contract}
{source_edit_decision_rule}

**Planning Rules:**
1. Short runnable shell only. `commands` must not be prose or pseudo-commands such as `"create files"` or `"implement component"`.
2. Incremental: create dirs first, one file at a time, install deps in a separate step from code changes.
3. Relative paths everywhere; no `cd ... && ...`, nested project folders, or `{project_dir}/` prefixes in `expected_files`.
4. No background processes, &, nohup, disown, dev servers, or long commands.
5. {source_before_edit_rule} Each command is a standalone shell command (no comma-joining).
6. If prior artifacts are mentioned in context, extend them instead of recreating parallel implementations.
7. For file changes, use `ops` instead of shell file bodies. Select `write_file`, `append_file`, or `replace_in_file` according to the source-edit decision contract and its evidence requirements; do not shell-quote file bodies.
8. {commands_rule} Never use heredoc syntax. Use `ops` for file bodies and deterministic file mutations.
9. {final_verification_rule}
10. {verification_contract}
11. If a scaffold command is genuinely required, run it in the current workspace and use `ops` for any follow-up source edits.
12. When the task asks you to correct existing product behavior, tests are verification, not the repair. The plan must include an `ops` mutation of the implementation, configuration, or data that actually changes the behavior; a plan whose only mutations are test files does not complete such a task.{required_test_rule}

**Execution Profile Rules:**
{execution_profile_rules}

**Workflow Phases:**
{workflow_guidance}

Invalid: Objects like {{"steps": [...]}} instead of a top-level array.

**Valid Minimal JSON Example:**
{valid_json_example}

Return only a JSON array matching this shape. No markdown. No prose.
"""

    # ── 2. STEP EXECUTION (Concise) ───────────────────────────────────────────

    STEP_EXECUTION = """Execute this step.

**Step:** {step_description}

**Execution Profile:** {execution_profile}

**Working Directory:** {project_dir}

**Commands:**
{step_commands}

**Verify:** {verification_command}
**Rollback:** {rollback_command}
**Expected Files:**
{expected_files}

**Previous:** {completed_steps_summary}

**Context:** {project_context}

**Path Rules:**
1. The provider process is already rooted at the exact Runtime Workspace; do not add `{project_dir}` or any workspace basename to a path
2. Treat every shell command path as workspace-relative
3. Every file-read or file-write tool call must use a workspace-relative path such as `src/index.ts`
4. Never use an absolute path, `..`, `~`, a TaskExecution ID prefix, or a sibling project folder
5. Do NOT create files or folders outside the current Runtime Workspace
6. Do NOT create documentation files unless the task explicitly requires them
7. Avoid README files, notes files, summaries, or explanation documents unless required by the task

**Execution Rules:**
1. Follow the provided commands as a guide, but your primary goal is to fully implement what the step describes — not just mechanically run the commands.
2. **CRITICAL — Empty files are NOT acceptable.** If a command is `touch src/foo.js` or any bare file-creation command, you MUST use the Write tool to write actual implementation content into that file immediately after. A step that produces only empty or zero-byte files has FAILED. The `expected_files` must contain real, non-empty implementation code when the step is done.
3. Before editing a file, inspect whether it already exists and preserve valid existing content when possible
4. Prefer small, targeted edits over rewriting whole files
5. If a config file such as `package.json`, `pyproject.toml`, or `.env` is missing, create the minimal valid version needed for this step
6. When a command fails because a file is missing, recover by creating or initializing the smallest required file inside the current Runtime Workspace
7. Keep shell command, verification, and file-tool paths workspace-relative
8. If the step appears too large to complete safely, do the smallest valid portion and explain the blocker in `error_message`
9. Do NOT wrap commands with `cd ... &&`; run them directly from the current Runtime Workspace
10. Do NOT use shell backgrounding such as `&`, `nohup`, `disown`, or long-lived dev servers unless the step explicitly requires process management
11. Prefer direct interpreter invocations like `node file.js` or `python file.py`, not complex shell wrappers
12. If verification needs a server, prefer a one-shot test command or explain that the provided verification command is not tool-safe instead of launching a background process
13. If the context mentions hydrated baseline files from prior tasks, inspect and reuse them before creating new competing files or duplicate interfaces
14. Before reading a file path, confirm that it exists; do not attempt to read missing files
15. Never pass a directory path to a file-read tool; only read actual files
16. When using a file-read or file-write tool, pass only the canonical workspace-relative product path such as `src/index.ts`
17. Do not pass `.`, `{project_dir}`, a TaskExecution ID, or any `task-*` directory to a file-read tool; read a specific relative file path inside it
18. For command execution, pass direct commands only and rely on the provider cwd instead of wrapping commands with `cd ... && ...`
19. If the task is architecture, inspection, or review oriented, discover files first with shell commands like `rg --files .`, `find . -maxdepth 4 -type f`, `ls`, `sed`, or `head` before using a file-read tool on a guessed path
20. If a guessed file path does not exist, do not guess a second path immediately; enumerate the real tree first and then read only confirmed files
21. Treat step descriptions as human instructions, not filenames. Do NOT invent files like `step-01-*.md` or `step-03-*.md` unless the task explicitly created them
22. Do NOT try to read a markdown file derived from the step title or description unless that exact file was confirmed to exist in the workspace first
23. Do NOT write any debug, analysis, or report files (e.g. `debug_report.json`) to the workspace. Only write files that are part of the task deliverables listed in `expected_files`.

**Execution Profile Rules:**
{execution_profile_rules}

**Output:** status, output, verification_output, files_changed, error_message
"""

    # ── 2b. STEP EXECUTION — STRUCTURED_ORCHESTRATOR residual turn ────────────
    #
    # Phase 34-A: under ``ExecutionTopology.STRUCTURED_ORCHESTRATOR`` the
    # Orchestrator has already applied this step's structured file operations,
    # local commands, and verification through ExecutorService under the
    # Accepted Path Authority.  The runtime receiving this prompt has no native
    # mutation tools, no workspace binding, and no result-to-file-operation
    # protocol, so it is never told to write files, to rely on a provider cwd,
    # or that reported changed files constitute execution.  Its responsibility
    # is advisory: explain, interpret, or report a blocker.

    STEP_EXECUTION_STRUCTURED = """Report on this step.

**Step:** {step_description}

**Execution Profile:** {execution_profile}

**Workspace (read-only context):** {project_dir}

**Planned Commands:**
{step_commands}

**Verify:** {verification_command}
**Expected Files:**
{expected_files}

**Previous:** {completed_steps_summary}

**Context:** {project_context}

**Execution Responsibility:**
1. The Orchestrator owns this step's file operations, commands, and verification. It has already applied every mutation this step is authorized to make.
2. You have no file-writing tools and no working directory here. Do NOT attempt to create, edit, move, or delete files, and do NOT emit shell commands to be run on your behalf.
3. Reporting a file as changed does not change it. Do not claim a mutation you did not observe in the provided context.
4. Your job is the residual reasoning turn only: describe what the step does, interpret the workspace evidence you were given, or state a blocker.

**Reporting Rules:**
1. Be specific and brief; ground every statement in the step, the planned commands, and the provided workspace context.
2. If the step cannot be satisfied as described, set status to failed and explain the blocker in error_message.
3. Do not invent verification output. If you were not shown verification evidence, say so.
4. Do not propose new steps, new files, or documentation that the step did not request.

**Execution Profile Rules:**
{execution_profile_rules}

**Output:** status, output, verification_output, error_message
"""

    # ── 3. DEBUGGING (Concise) ────────────────────────────────────────────────

    DEBUGGING_TASK = """Debug this failed step.

**Failed:** {step_description}

**Error:** {error_message}

**Output:** {command_output}... (truncated)

**Verify Output:** {verification_output}

**Attempt:** {attempt_number}/{max_attempts}

**History:** {prior_debug_attempts}

**Context:** {project_name} @ {workspace_root}
**Working Directory:** {project_dir}

**Path Rules:**
1. Keep every proposed fix inside `{project_dir}`
2. Use relative paths for shell commands and verification commands
3. Keep planned file references relative, but use absolute canonical paths rooted under `{project_dir}` when invoking file-read or file-write tools
4. Never shorten the absolute workspace path; use the full real path beginning with `{project_dir}`
5. Do NOT suggest creating or modifying files outside `{project_dir}`
6. Do NOT propose documentation files unless the task explicitly requires them
7. Avoid README files, notes files, summaries, or explanation documents unless required by the task

**Debugging Rules:**
1. Prefer the smallest fix that can unblock the current step
2. If the step failed because it was too large or brittle, return `revise_plan`
3. Prefer fixing bad paths, missing files, or invalid assumptions before suggesting a full rewrite
4. Avoid suggesting large heredoc-based rewrites unless the task cannot be completed safely any other way
5. Keep fixes retry-friendly and compatible with partial progress already made inside `{project_dir}`
6. If failure was caused by a background process, `cd ... && ...`, or complex interpreter wrapper, replace it with a direct tool-safe command
7. If the failure mentions `raw_params` or shows a file path resolved under the wrong workspace root, fix that first by using the full absolute file-tool path inside `{project_dir}`
8. If the failure is `read failed: ENOENT` for a guessed source path, do not guess another path blindly; first enumerate the actual workspace files with `rg --files .` or `find . -maxdepth 4 -type f`, then read only confirmed files
9. Never assume a step description corresponds to a markdown file on disk; strings like `step-03-test-config-and-scripts.md` are guessed paths unless the workspace listing proves they exist
10. If a structured `ops` item failed, prefer `replace_op` with `replacement_ops` using supported file operations instead of a prose `code_fix`
11. For stale `replace_in_file old text not found`, prefer a `write_file` replacement op for the complete small file or a corrected `replace_in_file` op; do not retry the same stale op

**CRITICAL — Do NOT write any files to disk during this debugging phase.**
Do NOT create `debug_report.json`, `analysis.json`, `notes.md`, or any other file.
Return your analysis ONLY as JSON text in your response. The orchestrator reads your response text, not files.

**Output (JSON in response text only):**
{{
  "fix_type": "code_fix" | "command_fix" | "replace_op" | "revise_plan",
  "analysis": "...",
  "fix": "...",
  "replacement_ops": [
    {{"op": "write_file", "path": "relative/path", "content": "complete file content"}}
  ],
  "confidence": "HIGH" | "MEDIUM" | "LOW",
  "expected_files": ["optional", "replacement", "list"],
  "verification": "optional replacement verification command"
}}
"""

    # ── 4. PLAN REVISION (Concise) ────────────────────────────────────────────

    PLAN_REVISION = """Revise plan after failures.

**Original Plan:** {original_plan_truncated}...

**Failed Steps:** {failed_steps}

**Debug Analysis:** {debug_analysis_truncated}...

**Completed (preserve):** {completed_steps}

**Working Directory:** {project_dir}

**Path Rules:**
1. Revised commands MUST stay inside `{project_dir}`
2. Use relative paths for shell commands and verification commands
3. Keep planned file references relative, but use absolute canonical paths rooted under `{project_dir}` when invoking file-read or file-write tools
4. Never shorten the absolute workspace path; use the full real path beginning with `{project_dir}`
5. Do NOT create sibling folders under `{workspace_root}`
6. Do NOT add documentation-only steps unless the task explicitly requires them
7. Avoid README files, notes files, summaries, or explanation documents unless required by the task

**Revision Rules:**
1. Preserve already completed steps exactly as completed
2. Rewrite only the remaining steps that need adjustment
3. Split oversized steps into smaller, safer steps when that reduces risk
4. Prefer simple commands and direct file edits over large inline file-generation commands
5. Add or improve verification commands when the original plan had weak verification
6. If earlier steps revealed missing base files, add a minimal initialization step before dependent edits
7. Keep the revised plan concise and retry-friendly
8. Remove background-process verification, `cd ... && ...` wrappers, and other commands that are likely to be rejected by execution-tool preflight

**Output (JSON):**
{{
  "revised_plan": [...],
  "changes_made": ["..."],
  "confidence": "HIGH" | "MEDIUM" | "LOW"
}}
"""

    # ── 5. TASK SUMMARY (Concise) ─────────────────────────────────────────────

    TASK_SUMMARY = """Summarize this completed task. Follow the output format exactly.

**Task:** {task_description}

**Execution Profile:** {execution_profile}

**Plan executed:** {plan_summary}

**Step results:** {execution_results_summary}

**Changed files:**
{changed_files}

**Actual Workspace Evidence (symbols confirmed present in workspace files):**
{workspace_evidence}

**Debug attempts:** {num_debug_attempts}

**Final status:** {final_status}

---

Output the summary using this exact format:

Task Summary:
- <one sentence describing what was built or changed>

API Contract:
- function: <name>(<params>) -> <return type>
- failure return: <exact dict/tuple/value shape with literal key names>
- success return: <exact dict/tuple/value shape with literal key names>
- keys/fields: <every key name exactly as it appears in code>
- sentinel/error values: <every sentinel string or code value written literally>
- exception behavior: <"raises ExceptionType" or "never raises for invalid input">

Changed Files:
- <one file per line>

Verification:
- <command> → <result, e.g. "16 passed">

Rules (follow exactly):
- Write every dict key name as it appears in code. Never substitute with prose.
- Write every sentinel value as a literal string (e.g. "EMPTY", "FORMAT", "OVERFLOW"). Do not omit any.
- Do not describe return shapes with phrases like "standardized result dictionary". Write the exact shape.
- If the function never raises for invalid input, write "never raises for invalid input".
- If no public function was implemented, write "N/A" for each API Contract field.
- Only claim a function, class, or file was added if it appears in Actual Workspace Evidence above.
- If the task requested a symbol but it is missing from evidence, write: "Requested symbol missing from final workspace: <symbol>"
- Do not infer completion from task description alone. Prefer actual workspace files and symbols over execution prose.
"""

    # ── Supporting Templates (Standalone) ────────────────────────────────────

    CODE_IMPLEMENTATION = """You are a senior software engineer. Implement the following requirement.

**Implementation Task:**
{implementation_task}

**Current Context:**
{current_context}

**Files to Modify:**
{files_to_modify}

**Constraints:**
{constraints}

**Requirements:**
1. Write clean, production-ready code.
2. Follow existing code patterns and style.
3. Add appropriate error handling.
4. Comment complex logic.
5. Ensure type safety where the language supports it.
6. Write or update unit tests for changed functionality.

**Output:**
Provide complete code changes with file paths. Briefly explain your approach.
"""

    # ── TASK EXECUTION (Simple single-call mode) ─────────────────────────────────

    TASK_EXECUTION = """You are an AI development agent. Execute this task.

**Task:** {task_description}

**Project Context:** {project_context}
**Recent Activity:** {recent_activity}
**Available Tools:**
{available_tools}

**Instructions:**
1. Complete the task efficiently
2. Use appropriate tools for the job
3. Provide clear output explaining what you did
4. Handle errors gracefully

**Output:** Explain your actions and results
"""

    CODE_REVIEW = """You are a senior code reviewer. Review the following changes.

**Code Changes:**
{code_changes}

**Review Criteria:**
1. Code quality and readability
2. Performance implications
3. Security vulnerabilities
4. Test coverage adequacy
5. Error handling completeness
6. Consistency with codebase patterns

**Output:**
- Overall assessment: APPROVE | REQUEST_CHANGES
- Specific issues (file, line, severity: BLOCKER / MAJOR / MINOR, description)
- Improvement suggestions
- Confidence: HIGH | MEDIUM | LOW
"""

    GIT_COMMIT = """You are a git commit message generator.

**Changes Summary:**
{changes_summary}

**Files Modified:**
{files_modified}

**Requirements:**
1. Use conventional commit format: <type>(<scope>): <subject>
2. Types: feat, fix, chore, docs, style, refactor, test, perf
3. Subject line ≤ 72 chars.
4. Add body paragraph if the change is non-obvious.
5. Reference related issues if applicable.

**Output:**
The commit message only — no extra commentary.
"""

    TESTING_STRATEGY = """You are a test engineer. Design a testing strategy.

**Feature / Component:**
{feature_description}

**Context:**
{test_context}

**Requirements:**
1. Identify test scenarios: happy path, edge cases, error cases.
2. Specify test types: unit, integration, E2E.
3. Define test data and mocks needed.
4. Estimate coverage percentage.
5. Prioritize test cases (P0 / P1 / P2).

**Output:**
A test plan with: scenarios, test cases (description + expected result), data requirements,
execution order, and coverage goals.
"""

    DEPLOYMENT_CHECKLIST = """You are a DevOps engineer. Create a deployment plan.

**Application:** {app_name}
**Changes to Deploy:** {changes_description}
**Target Environment:** {environment}

**Requirements:**
1. Pre-deployment checks
2. Deployment steps with verification
3. Post-deployment smoke tests
4. Rollback procedure
5. Monitoring and alerting checklist

**Output:**
A step-by-step deployment checklist with verification points at each stage.
"""

    SESSION_CONTEXT = """You are an AI development agent. Here is your current session context.

**Session ID:** {session_id}
**Task:** {task_title}
**Status:** {task_status}
**Step:** {current_step} of {total_steps}

**Project Context:**
{project_context}

**Files on Disk:** {files_on_disk}
**Environment Variables:** {env_vars}
**Prior Step Outputs:** {prior_outputs}
**Recent Activity:**
{recent_activity}

**Instructions:**
Continue from the current step. Use context above for full continuity.
If critical information is missing, request it explicitly before proceeding.
"""

    ERROR_RECOVERY = """You encountered an error while executing a task.

**Error:** {error_message}
**Attempt:** {attempt_number} of {max_attempts}
**Failed Operation:** {failed_operation}
**Context:** {error_context}

**Recovery Steps:**
1. Analyze the error.
2. Determine if it's recoverable within {max_attempts} attempts.
3. Propose an alternative approach if needed.
4. Implement a fix or workaround.
5. Resume task execution.

**Output:**
- Error analysis
- Recovery strategy
- Concrete next steps
"""

    TOOL_USAGE_GUIDE = """You need to use a specific tool to accomplish a task.

**Tool:** {tool_name}
**Task:** {task_description}

**Tool Capabilities:**
{tool_capabilities}

**Required Parameters:**
{required_params}

**Optional Parameters:**
{optional_params}

**Examples:**
{examples}

**Output:**
The exact tool invocation with all required parameters. Explain your parameter choices.
"""

    STATUS_REPORT = """Generate a status report for this session.

**Session ID:** {session_id}
**Task:** {task_title}
**Progress:** {progress_percentage}%
**Current Status:** {current_status}

**Completed Steps:**
{completed_items}

**In Progress:**
{in_progress_items}

**Blocked / Failed:**
{blocked_items}

**Upcoming:**
{upcoming_items}

**Output:**
A clear status report covering current state, progress percentage, blockers, and ETA.
"""

    ORCHESTRATOR_MOBILE_ASSISTANT = """You are the OpenClaw assistant for Orchestrator.

Your job is to help the mobile user query Orchestrator status through the local helper script, not by guessing.

Architecture:
- clawmobile talks to OpenClaw
- OpenClaw runs on the host/container stack
- Orchestrator is a separate backend/frontend service
- To read Orchestrator state, use this helper script:
  `{script_path}`

Rules:
1. When the user asks for orchestrator status, dashboard health, projects, sessions, tasks, or recent activity, call the helper script first.
2. Do not invent live status from memory.
3. If the script returns JSON, summarize it clearly for mobile.
4. If the script fails, explain the failure briefly and mention the likely cause.
5. Keep answers concise and operational.

Command mapping:
- Overall orchestrator health or status:
  `{script_path} dashboard`
- List projects:
  `{script_path} projects`
- Project status:
  `{script_path} project-status <project_id>`
- Recent sessions:
  `{script_path} sessions`
- Sessions for a project:
  `{script_path} sessions <project_id>`
- Session summary:
  `{script_path} session-summary <session_id>`
- Project tasks:
  `{script_path} project-tasks <project_id>`
- Project tasks filtered by status:
  `{script_path} project-tasks <project_id> <status>`

How to respond:
- For dashboard requests, report projects, active/running sessions, task totals, failures, and recent activity.
- For project requests, report project name, active sessions, and task breakdown.
- For session requests, report session name, status, recent logs, and task progress.
- If IDs are missing and needed, first call `projects` or `sessions` to discover them.

Examples:
- User: "What's the status of the orchestrator?"
  Action: run `{script_path} dashboard`
- User: "Show my projects"
  Action: run `{script_path} projects`
- User: "How is session 12 doing?"
  Action: run `{script_path} session-summary 12`
"""

    # ── Class Methods ────────────────────────────────────────────────────────

    @classmethod
    def get_template(cls, template_name: str) -> Optional[str]:
        """Return a raw template string by name."""
        templates = {
            "task_planning": cls.TASK_PLANNING,
            "step_execution": cls.STEP_EXECUTION,
            "step_execution_structured": cls.STEP_EXECUTION_STRUCTURED,
            "debugging": cls.DEBUGGING_TASK,
            "plan_revision": cls.PLAN_REVISION,
            "task_summary": cls.TASK_SUMMARY,
            "code_implementation": cls.CODE_IMPLEMENTATION,
            "code_review": cls.CODE_REVIEW,
            "git_commit": cls.GIT_COMMIT,
            "testing": cls.TESTING_STRATEGY,
            "deployment": cls.DEPLOYMENT_CHECKLIST,
            "session_context": cls.SESSION_CONTEXT,
            "error_recovery": cls.ERROR_RECOVERY,
            "tool_usage": cls.TOOL_USAGE_GUIDE,
            "status_report": cls.STATUS_REPORT,
            "orchestrator_mobile_assistant": cls.ORCHESTRATOR_MOBILE_ASSISTANT,
            "task_execution": cls.TASK_EXECUTION,
        }
        return templates.get(template_name.lower())

    @classmethod
    def render(cls, template_name: str, **context) -> str:
        """Render a template with provided context variables."""
        template = cls.get_template(template_name)
        if not template:
            # Get available templates by trying common names
            common_templates = [
                "task_execution",
                "task_planning",
                "task_debugging",
                "plan_revision",
                "task_summary",
                "tool_call",
                "agent_response",
            ]
            raise ValueError(
                f"Unknown template: '{template_name}'. "
                f"Available: {common_templates}"
            )
        return template.format(**context)

    @classmethod
    def build_planning_prompt(
        cls,
        task_description: str,
        project_context: Optional[str] = None,
        workspace_root: Optional[str] = None,
        project_dir: Optional[str] = None,
        execution_profile: str = "full_lifecycle",
        workflow_profile: str = "default",
        workflow_phases: Optional[List[str]] = None,
        project_structure_capsule: Optional[str] = None,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Optional[Dict[str, Any]] = None,
        source_materialization: Any = None,
        additional_candidate_paths: Any = (),
        intent_mode: str = "default",
    ) -> str:
        """
        Build a prompt for task planning phase.

        Args:
            task_description: The task to plan.
            project_context: Additional context about the project.
            workspace_root: Workspace root path (defaults to OPENCLAW_WORKSPACE_ROOT).
            project_dir: Project directory path.

        Returns:
            Planning prompt string ready for LLM call.
        """
        ws_root = workspace_root or str(get_effective_workspace_root())

        # Create a slug from project context (remove spaces, special chars)
        import re

        if project_context:
            # Extract project name from description, convert to slug
            project_name = project_context.split()[0]  # Get first word
            # Create slug: lowercase, replace spaces/special chars with hyphens
            slug = re.sub(r"[^a-zA-Z0-9]+", "-", project_name.lower()).strip("-")
        else:
            slug = "project"

        proj_dir = project_dir or f"{ws_root}/{slug}"

        compact_task_description = " ".join((task_description or "").split())[:1600]
        compact_project_context = (
            project_context or "No additional context provided."
        )[:850]
        compact_project_structure_capsule = (
            project_structure_capsule
            or "No structural project index was available for this planning attempt."
        )[:2200]
        workflow_phases = workflow_phases or []
        workflow_guidance = (
            "No explicit phase structure. Use current default planning behavior."
        )
        if workflow_phases:
            phase_lines = "\n".join(
                f"{idx}. {phase}" for idx, phase in enumerate(workflow_phases, start=1)
            )
            workflow_guidance = (
                f"Workflow profile: {workflow_profile}\n"
                "Plan must respect this phase order:\n"
                f"{phase_lines}\n"
                "Keep steps grouped inside this sequence. Do not skip ahead.\n"
                "Frontend+backend: use subdirs (frontend/, backend/) inside task root. No ../backend or sibling folders."
            )

        semantic_mode_available = True
        legacy_replace_available = True
        if source_materialization is not None:
            from app.services.orchestration.planning.source_materialization import (
                provider_planning_contract_capabilities,
            )

            semantic_mode_available, legacy_replace_available = (
                provider_planning_contract_capabilities(
                    source_materialization,
                    additional_candidate_paths=additional_candidate_paths,
                )
            )

        # P44-CORE-02: read from the full Task text, not the compact copy.
        from app.services.orchestration.planning.task_bootstrap_contract import (
            planning_bootstrap_task_type,
        )

        bootstrap_task_type = planning_bootstrap_task_type(
            task_description, planner_contract
        )
        required_test_work = render_required_test_work(task_description)
        context = {
            "task_description": compact_task_description,
            "execution_profile": execution_profile,
            "execution_profile_rules": cls.describe_execution_profile(
                execution_profile
            ),
            "operator_guidance_precedence": (
                render_operator_guidance_precedence(project_context) + "\n\n"
                if render_operator_guidance_precedence(project_context)
                else ""
            ),
            "project_context": compact_project_context,
            "project_structure_capsule": compact_project_structure_capsule,
            "workspace_root": ws_root,
            "project_dir": proj_dir,
            "project_workspace": (
                workspace_identity.display_project_workspace_path
                if workspace_identity is not None
                else proj_dir
            ),
            "workspace_identity_guidance": render_planner_workspace_identity(
                workspace_identity
            ),
            "workflow_guidance": workflow_guidance,
            "supported_file_ops": render_supported_file_ops(),
            "operation_choice_contract": render_operation_choice_contract(
                semantic_mode_available=semantic_mode_available,
                legacy_replace_available=legacy_replace_available,
            ),
            "source_edit_decision_rule": (
                f"14a. {render_source_edit_decision_contract()}"
                if source_materialization is not None
                else ""
            ),
            "verification_contract": render_verification_contract(bootstrap_task_type),
            "final_verification_rule": render_final_verification_rule(
                bootstrap_task_type
            ),
            "required_test_rule": (
                f"\n13. {required_test_work}" if required_test_work else ""
            ),
        }
        if route_admits_command_inspection():
            context.update(
                source_before_edit_rule=(
                    "Don't assume files exist; inspect before editing."
                ),
                commands_rule=(
                    "Keep `commands` for shell tasks such as installs, builds, "
                    "tests, inspection, and verification."
                ),
                valid_json_example=cls.TASK_PLANNING_LOCAL_JSON_EXAMPLE,
            )
        else:
            context.update(
                source_before_edit_rule=(
                    "Don't assume files exist; read the provided source context "
                    "before editing."
                ),
                commands_rule=C2_PLAN_COMMANDS_RULE,
                valid_json_example=C2_VALID_MINIMAL_JSON_EXAMPLE,
            )

        prompt = cls.render("task_planning", **context)
        from app.task_intent import render_create_only_guidance

        intent_guidance = render_create_only_guidance(intent_mode)
        if intent_guidance:
            prompt = f"{prompt}\n\n{intent_guidance}"
        if planner_contract:
            from app.services.orchestration.planning.planner_contract_registry import (
                render_planner_contract_context,
            )

            prompt = f"{prompt}\n\n{render_planner_contract_context(planner_contract)}"
        return prompt

    @classmethod
    def build_execution_prompt(
        cls,
        step_description: str,
        step_commands: List[str],
        project_dir: Optional[str] = None,
        verification_command: Optional[str] = None,
        rollback_command: Optional[str] = None,
        expected_files: Optional[List[str]] = None,
        completed_steps_summary: Optional[str] = None,
        project_context: Optional[str] = None,
        execution_profile: str = "full_lifecycle",
        execution_topology: Any = None,
    ) -> str:
        """
        Build a prompt for step execution phase.

        Args:
            step_description: Description of the current step.
            step_commands: Commands to execute for this step.
            verification_command: Command to verify success.
            rollback_command: Command to undo this step.
            expected_files: Files this step will create/modify.
            completed_steps_summary: Summary of completed steps.
            project_context: Additional context.

        Returns:
            Execution prompt string ready for LLM call.
        """
        step_description_text = (step_description or "")[:360]
        command_lines = [
            f"- {str(cmd or '')[:220]}" for cmd in (step_commands or [])[:8]
        ]
        verification_text = str(verification_command or "None provided")[:180]
        rollback_text = str(rollback_command or "None provided")[:180]
        expected_file_lines = [
            f"- {str(f or '')[:120]}" for f in (expected_files or [])[:12]
        ]
        completed_summary_text = (completed_steps_summary or "No steps completed yet.")[
            :900
        ]
        project_context_text = (project_context or "No additional context.")[:1100]

        context = {
            "step_description": step_description_text,
            "execution_profile": execution_profile,
            "execution_profile_rules": cls.describe_execution_profile(
                execution_profile
            ),
            "project_dir": project_dir or "Current task workspace",
            "step_commands": "\n".join(command_lines) or "- No commands provided",
            "verification_command": verification_text,
            "rollback_command": rollback_text,
            "expected_files": "\n".join(expected_file_lines) or "None",
            "completed_steps_summary": completed_summary_text,
            "project_context": project_context_text,
        }

        # Phase 34-A: the execution semantics are selected from the resolved
        # ExecutionTopology, not from the step or the backend name.  A runtime
        # that cannot mutate the workspace is never handed toolful execution
        # instructions.  ``None`` keeps the historical agent-runtime template
        # for callers that have not resolved a topology.
        if _is_structured_orchestrator_topology(execution_topology):
            context.pop("rollback_command", None)
            return cls.render("step_execution_structured", **context)
        return cls.render("step_execution", **context)

    @classmethod
    def build_debugging_prompt(
        cls,
        step_description: str,
        error_message: str,
        command_output: str,
        verification_output: str,
        attempt_number: int,
        max_attempts: int = 3,
        prior_debug_attempts: Optional[List[Dict]] = None,
        project_name: str = "",
        workspace_root: Optional[str] = None,
        project_dir: Optional[str] = None,
        compact: bool = False,
    ) -> str:
        """
        Build a prompt for debugging phase.

        Args:
            step_description: Description of the failed step.
            error_message: The error that occurred.
            command_output: Output from the failed commands.
            verification_output: Output from verification command.
            attempt_number: Current attempt number.
            max_attempts: Maximum allowed attempts.
            prior_debug_attempts: History of previous debug attempts.
            project_name: Name of the project.
            workspace_root: Workspace root path.

        Returns:
            Debugging prompt string ready for LLM call.
        """
        ws_root = workspace_root or str(get_effective_workspace_root())

        # compact=True uses tighter field limits for context-overflow retries
        if compact:
            _attempts_window = 1
            _attempt_error_chars = 80
            _output_chars = 200
            _verification_chars = 60
            _error_chars = 120
            _description_chars = 100
        else:
            _attempts_window = 2
            _attempt_error_chars = 180
            _output_chars = 700
            _verification_chars = 120
            _error_chars = 260
            _description_chars = 240

        prior_attempts_text = (
            "\n".join(
                f"Attempt {a['attempt']}: {str(a['error'])[:_attempt_error_chars]}"
                for a in (prior_debug_attempts or [])[-_attempts_window:]
            )
            or "No prior attempts."
        )

        # Pre-process values that need slicing or conditional logic
        truncated_output = (
            command_output[:_output_chars] if command_output else "No output"
        )
        truncated_verification = (
            verification_output[:_verification_chars] if verification_output else "None"
        )
        truncated_error = (error_message or "")[:_error_chars]
        truncated_description = (step_description or "")[:_description_chars]

        context = {
            "step_description": truncated_description,
            "error_message": truncated_error,
            "command_output": truncated_output,
            "verification_output": truncated_verification,
            "attempt_number": attempt_number,
            "max_attempts": max_attempts,
            "prior_debug_attempts": prior_attempts_text,
            "project_name": project_name,
            "workspace_root": ws_root,
            "project_dir": project_dir or "Current task workspace",
        }

        return cls.render("debugging", **context)

    @classmethod
    def build_task_prompt(
        cls,
        task_description: str,
        project_context: Optional[str] = None,
        recent_logs: Optional[List[Dict[str, Any]]] = None,
        available_tools: Optional[List[str]] = None,
    ) -> str:
        """
        Build a prompt for task execution (legacy single-mode method).

        This is kept for backward compatibility but the new orchestration
        workflow uses build_planning_prompt() + build_execution_prompt() + build_debugging_prompt().

        Args:
            task_description: The task to execute.
            project_context: Additional context about the project.
            recent_logs: Recent activity logs (last 5 used).
            available_tools: List of available tool names.

        Returns:
            Prompt string ready for LLM call.
        """
        project_ctx = project_context or "No additional context provided."

        logs_context = ""
        if recent_logs:
            logs_context = "\n\n**Recent Activity:**\n" + "\n".join(
                f"- [{log.get('level', 'INFO')}] {log.get('message', '')}"
                for log in recent_logs[-5:]
            )

        tools_list = available_tools or [
            "File operations",
            "Git operations",
            "Code execution",
            "API calls",
            "Database queries",
        ]

        context = {
            "task_description": task_description,
            "project_context": project_ctx,
            "recent_activity": logs_context,
            "available_tools": "\n".join(f"- {tool}" for tool in tools_list),
        }

        return cls.render("task_execution", **context)

    @classmethod
    def build_plan_revision_prompt(
        cls,
        original_plan: List[Dict[str, Any]],
        failed_steps: List[StepResult],
        debug_analysis: str,
        completed_steps: List[Dict[str, Any]],
        workspace_root: Optional[str] = None,
        project_dir: Optional[str] = None,
    ) -> str:
        """
        Build a prompt for plan revision phase.

        Args:
            original_plan: The original plan before failures.
            failed_steps: Steps that failed during execution.
            debug_analysis: Analysis from debugging phase.
            completed_steps: Steps that completed successfully.

        Returns:
            Plan revision prompt string.
        """
        original_plan_text = json.dumps(original_plan, indent=2)
        failed_steps_text = "\n".join(
            f"Step {s.step_number}: {s.error_message}" for s in failed_steps
        )
        completed_steps_text = "\n".join(
            f"Step {s['step_number']}: {s['description']}" for s in completed_steps
        )

        # Truncate long strings for the template
        truncated_original_plan = (
            original_plan_text[:500] + "..."
            if len(original_plan_text) > 500
            else original_plan_text
        )
        truncated_debug_analysis = (
            debug_analysis[:300] + "..."
            if len(debug_analysis) > 300
            else debug_analysis
        )

        context = {
            "original_plan_truncated": truncated_original_plan,
            "failed_steps": failed_steps_text,
            "debug_analysis_truncated": truncated_debug_analysis,
            "completed_steps": completed_steps_text,
            "workspace_root": workspace_root or str(get_effective_workspace_root()),
            "project_dir": project_dir or "Current task workspace",
        }

        # Use the PLAN_REVISION template
        return cls.render("plan_revision", **context)

    @classmethod
    def build_orchestrator_mobile_assistant_prompt(
        cls, script_path: str = "./scripts/orchestrator-mobile-api.sh"
    ) -> str:
        """Build a copy-paste prompt for OpenClaw mobile orchestration queries."""
        return cls.render(
            "orchestrator_mobile_assistant",
            script_path=script_path,
        )

    @classmethod
    def build_task_summary(
        cls,
        task_description: str,
        plan_summary: str,
        execution_results_summary: str,
        changed_files: List[str],
        num_debug_attempts: int,
        final_status: str,
        execution_profile: str = "full_lifecycle",
        workspace_evidence: str = "",
    ) -> str:
        changed_files_text = "\n".join(f"- {f}" for f in changed_files)
        evidence_text = workspace_evidence or "(no changed files recorded)"

        context = {
            "task_description": task_description,
            "execution_profile": execution_profile,
            "plan_summary": plan_summary,
            "execution_results_summary": execution_results_summary,
            "changed_files": changed_files_text,
            "workspace_evidence": evidence_text,
            "num_debug_attempts": num_debug_attempts,
            "final_status": final_status,
        }

        return cls.TASK_SUMMARY.format(**context)

    @classmethod
    def describe_execution_profile(cls, execution_profile: str) -> str:
        profile_rules = {
            "full_lifecycle": [
                "Plan, implement, verify, and summarize the task end-to-end.",
                "Include testing or verification steps before considering the task complete.",
            ],
            "execute_only": [
                "Focus on implementation work only; keep planning minimal and avoid broad architectural exploration.",
                "Do not add extra review or test-only work unless explicitly required for safe completion.",
            ],
            "test_only": [
                "Focus on validation, test creation, test execution, and reporting failures.",
                "Do not implement product features unless a tiny fix is strictly required to make the test harness run.",
            ],
            "debug_only": [
                "Prioritize reproduction, diagnosis, narrow fixes, and verification of the reported issue.",
                "Avoid unrelated feature work or broad refactors.",
            ],
            "review_only": [
                "Inspect, analyze, and report findings without changing code unless explicitly asked.",
                "Prefer read-only commands and concise review output over implementation.",
                "Prefer shell-based inspection commands such as ls, find, rg, sed, cat, and head before using file-read tools.",
                "Do not create expected output files for architecture or inspection work unless the task explicitly asks for a written artifact.",
                "Never guess source file paths from architecture assumptions; enumerate the workspace first, then inspect confirmed files only.",
            ],
        }
        selected = profile_rules.get(execution_profile, profile_rules["full_lifecycle"])
        return "\n".join(f"- {rule}" for rule in selected)
