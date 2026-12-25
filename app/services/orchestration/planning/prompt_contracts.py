"""Shared prompt contract snippets for planning prompts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.services.orchestration.operations.file_ops_contract import (
    render_supported_file_ops,
)

# The Task as the user wrote it.  Cutting it drops requirements nobody else
# states, so the bound only protects the request size.
MAX_TASK_CHARS = 6000

OPERATOR_GUIDANCE_PRECEDENCE_LINE = (
    "Operator Guidance is project-level instruction. If it conflicts with the "
    "task description, follow Operator Guidance unless a validator/safety rule "
    "forbids it."
)


def render_step_output_contract() -> str:
    """Describe the provider shape without requiring route-inapplicable fields."""

    return (
        "Each step needs description, verification, expected_files; use commands "
        "or structured ops. step_number/rollback optional; array order controls."
    )


def extract_operator_guidance_block(project_context: str | None) -> str:
    """Return the rendered Operator Guidance block from project context, if any."""

    lines = str(project_context or "").splitlines()
    for idx, line in enumerate(lines):
        if line.strip().lower() != "operator guidance":
            continue
        block = ["Operator Guidance"]
        for candidate in lines[idx + 1 :]:
            stripped = candidate.strip()
            if not stripped:
                break
            if stripped.startswith(("  - ", "- ")):
                block.append(candidate)
                continue
            break
        return "\n".join(block) if len(block) > 1 else ""
    return ""


def render_operator_guidance_precedence(project_context: str | None) -> str:
    if extract_operator_guidance_block(project_context):
        return OPERATOR_GUIDANCE_PRECEDENCE_LINE
    return ""


def render_ops_first_contract(
    *,
    semantic_mode_available: bool = True,
    legacy_replace_available: bool = True,
) -> str:
    if semantic_mode_available:
        if legacy_replace_available:
            replace_shapes = (
                "replace legacy {op,path,old,new} or semantic "
                "{op,path,target_id,new}; replace forms are exclusive."
            )
        else:
            replace_shapes = "replace semantic {op,path,target_id,new} only."
    elif legacy_replace_available:
        replace_shapes = (
            "replace legacy {op,path,old,new}; semantic target mode is unavailable "
            "and must not be emitted."
        )
    else:
        replace_shapes = (
            "no replace operation; semantic target mode and legacy replace mode are "
            "unavailable without grounded current source."
        )
    return (
        "Use `ops` for file writes; put source in write_file/append_file/replace_in_file, not shell. "
        f"Supported ops: {render_supported_file_ops()}. "
        "Shapes: write/append {op,path,content}; "
        f"{replace_shapes} mkdir/delete {{op,path}}."
    )


def render_operation_choice_contract(
    *,
    semantic_mode_available: bool = True,
    legacy_replace_available: bool = True,
) -> str:
    """Render only the replace modes available to the current Planning task.

    The default preserves the existing contract for callers that do not yet
    have a provider-safe source projection.  Production Planning passes the
    filtered materialization capabilities so unavailable replace syntax is not
    advertised to the provider.
    """

    if semantic_mode_available and legacy_replace_available:
        return (
            "Accepted replace shapes are `{op,path,old,new}` or `{op,path,target_id,new}`. "
            "For replace_in_file, use a listed Orchestrator `target_id` for the exact path "
            "only when the change lies entirely within its `target_region_text`; "
            "otherwise use exact `old` plus `new` from current evidence. Never mix `old` "
            "with `target_id`, invent IDs, or emit selector internals (offsets, versions, "
            "hashes, or derivation data)."
        )
    if semantic_mode_available:
        return (
            "Semantic target mode is available. Use only a listed Orchestrator "
            "`target_id` for `replace_in_file`, and only when the change lies entirely "
            "within its `target_region_text`; do not emit `old` or selector internals."
        )
    if legacy_replace_available:
        return (
            "Semantic target mode is unavailable for this task. Do not emit `target_id`. "
            "The only supported replace shape is `{op,path,old,new}`; use exact `old` "
            "plus `new` from the supplied current source evidence. Do not emit selector "
            "internals or fabricate replacement text."
        )
    return (
        "Semantic target mode is unavailable for this task. Do not emit `target_id`. "
        "Legacy replace mode is unavailable because no exact current source evidence "
        "is supplied. Do not fabricate `old` text; use only non-replace operations "
        "such as authorized `write_file`, `append_file`, `mkdir`, or `delete_file`."
    )


def render_source_edit_decision_contract() -> str:
    """Give Planning a short, explicit create/edit/rewrite decision rule."""

    return (
        "`write_file` replaces the whole file. New files require creation "
        "authorization and `expected_files`. For a localized existing-file "
        "change, prefer an available precise `replace_in_file`; exact `old` "
        "must be unique in supplied same-path source, and stale, missing, or "
        "ambiguous text must not be guessed. Existing-file `write_file` is only "
        "for task-required full rewrites with complete GR2-grounded source and "
        "replacement content; preserve imports, helpers, definitions, and "
        "behavior unless authorized to change them, and state whole-file intent "
        "in the description."
    )


def render_existing_file_mutation_contract(
    *, legacy_replace_available: bool = True
) -> str:
    """Render the legal operation shapes for creating vs. mutating a file.

    The validator authorizes a whole-file ``write_file`` against an already
    existing path only when the step states that replacement intent, and
    otherwise expects a grounded ``replace_in_file``.  Planning previously
    received neither fact, so a correct edit could be rejected purely on the
    verb chosen for the step description.
    """

    if not legacy_replace_available:
        return ""
    return (
        "Existing file: no bare `write_file`. It replaces the entire file, so "
        "prefer `replace_in_file` with exact current `old` text for a localized "
        "change. Use `write_file` only for a task-required complete rewrite with "
        "full grounded source and complete replacement content; state the "
        "whole-file intent (replace/rewrite/overwrite/rebuild/preserve) in `description` "
        "as the validator requires. New file: complete `write_file` content "
        "only when creation is authorized, listed in that step's `expected_files`."
    )


def render_existing_file_write_contract() -> str:
    """Render the grounded whole-file route without advertising replace syntax."""

    return (
        "Existing file: no bare `write_file`. It replaces the entire file. "
        "Use it only for a task-required complete rewrite with the full current "
        "source grounded for GR2, complete replacement content, and explicit "
        "whole-file intent (replace/rewrite/overwrite/rebuild/preserve) in "
        "`description`. New file: complete `write_file` content only when "
        "creation is authorized and listed in that step's `expected_files`."
    )


def route_admits_command_inspection() -> bool:
    """Whether the active execution route runs inspection/shell Plan commands.

    P44-CORE-01-R1: read from the Plan-admission predicate the capability
    contract already uses; False only on the C2 Sandbox route, whose sole Plan
    command channel is the step's admitted verification.
    """

    from app.services.orchestration.validation.validator import ValidatorService

    return ValidatorService._route_admits_step_commands(["ls"], None, Path("."))


C2_PLAN_COMMANDS_RULE = (
    "This route runs no inspection, shell, install, or build commands; "
    "`commands` may hold only the step's one admitted verification command."
)


# The C2 example plan: every command and verification is one the C2 route
# admits (checked against the admission predicates in the R1 regression).
C2_VALID_MINIMAL_JSON_EXAMPLE = """[
  {
    "description": "Create the smallest required files and their test",
    "ops": [
      {"op": "write_file", "path": "notes.py", "content": "def title():\\n    return \\"Notes\\"\\n"},
      {"op": "write_file", "path": "tests/test_notes.py", "content": "from notes import title\\n\\n\\ndef test_title():\\n    assert title() == \\"Notes\\"\\n"}
    ],
    "commands": [],
    "verification": null,
    "expected_files": ["notes.py", "tests/test_notes.py"]
  },
  {
    "description": "Run the test files this Task is about",
    "commands": [],
    "verification": "python -m pytest -q tests/test_notes.py",
    "expected_files": []
  }
]"""


def render_final_verification_examples() -> str:
    if not route_admits_command_inspection():
        return "`pytest` or `python -m pytest`"
    return "`npm run build`, `pytest`, or `python -m pytest`"


def render_shell_fallback_limits() -> str:
    if not route_admits_command_inspection():
        return (
            f"{C2_PLAN_COMMANDS_RULE} No heredocs or pseudo-commands. "
            "Put file content in `ops`."
        )
    return (
        "Shell is only for installs, builds, tests, inspection, and small commands; "
        "keep under 900 chars, relative, runnable. "
        "No heredocs, background processes, absolute helpers, parent traversal, pseudo-commands. "
        "If content needs quoting, move that content into `ops`."
    )


def _is_artifact_only_task(bootstrap_task_type: Any = None) -> bool:
    return str(bootstrap_task_type or "").upper() == "ARTIFACT_ONLY"


def render_test_scaffold_contract(bootstrap_task_type: Any = None) -> str:
    if _is_artifact_only_task(bootstrap_task_type):
        return (
            "ARTIFACT-ONLY Task: do not add source-code tests or a compile step "
            "solely for this deliverable. Preserve any explicit user-requested "
            "executable verification; otherwise use a bounded workspace-content "
            "assertion. Never invent paths."
        )
    lead = (
        "Tests: inspect tests; compile Python."
        if route_admits_command_inspection()
        else "Tests: read the provided tests."
    )
    return (
        f"{lead} Explicit new/regression intent "
        "require a supported test mutation (append_file, replace_in_file, or authorized "
        "write_file) per target; inspection, verification, or expected_files alone "
        "do not satisfy it. Never invent paths."
    )


def render_required_test_work(task_text: str | None) -> str:
    """The Task's explicit new-test requirement, for the Plan contract.

    P44-CORE-02: read from the same requirement the Bootstrap and Validator
    gates enforce, so first-pass Planning is told before it plans. Empty when
    the Task states no such requirement.
    """

    from app.services.orchestration.planning.task_bootstrap_contract import (
        explicit_test_writing_requirement,
    )

    requirement = explicit_test_writing_requirement(task_text or "")
    sentences = requirement.sentences
    if not sentences:
        return ""
    quoted = "; ".join(f'"{sentence[:160]}"' for sentence in sentences[:2])
    if requirement.new_file_required:
        instruction = (
            "create a new test file at a path absent from the current workspace "
            "with a supported file operation, list that path in the step's "
            "expected_files, and verify by running it"
        )
    else:
        instruction = (
            "add or extend a test file with a supported file operation "
            "(an existing editable test or a new test path in that step's "
            "expected_files) and verify by running it"
        )
    return (
        f"Required test work ({quoted}): {instruction}; running existing tests "
        "alone does not satisfy it."
    )


VERIFICATION_SHAPE_RULE = "`verification` must be a single shell string or null"


def render_verification_contract(bootstrap_task_type: Any = None) -> str:
    if _is_artifact_only_task(bootstrap_task_type):
        return (
            "ARTIFACT-ONLY VERIFICATION CONTRACT: use an applicable workspace-"
            "content or artifact assertion with a failure signal. A project test, "
            "build, or compile is not required unless the Task explicitly requests "
            "it and the resolved execution capability admits it."
        )
    return (
        "`verification` alone does not make a step runnable. A non-null value "
        "must be a project test, build, compile, or workspace-content assertion "
        "with a failure signal, admitted by the resolved execution capability "
        "contract. Prefer a safe focused check of requested Task behavior, "
        "else appropriate existing regression tests; model-declared checks are "
        "not independent acceptance."
    )


def render_repair_verification_contract(bootstrap_task_type: Any = None) -> str:
    """Shape plus semantics, for every repair prompt that returns a complete Plan."""

    return (
        f"{VERIFICATION_SHAPE_RULE}. "
        f"{render_verification_contract(bootstrap_task_type)}"
    )


def render_final_verification_rule(bootstrap_task_type: Any = None) -> str:
    if _is_artifact_only_task(bootstrap_task_type):
        return (
            "Include exactly one final meaningful verification step. For an "
            "artifact-only Task, prefer a bounded workspace-content assertion; "
            "do not add a project test, build, or compile solely to satisfy this rule."
        )
    return (
        "Include exactly one final meaningful verification/build step such as "
        f"{render_final_verification_examples()}"
    )
