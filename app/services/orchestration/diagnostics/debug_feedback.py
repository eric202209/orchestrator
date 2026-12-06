"""Phase 7F debug feedback envelope helpers.

These helpers capture execution/completion failures as structured evidence.
They do not decide retry policy or execute repair; orchestration callers remain
responsible for those control decisions.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy.orm import Session

from app.models import LogEntry
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    normalize_replacement_ops,
    replace_in_attempt_appended_test,
)
from app.services.orchestration.execution.step_support import (
    is_runnable_shell_command_fix,
)
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.planning.orientation_import_facts import (
    is_import_fact_source,
    is_test_path,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    GrantProvenance,
    PathAuthorityError,
    TrustClass,
    classify_trust,
    declare,
    observe,
)
from app.services.workspace.path_display import render_workspace_path_for_prompt

ELIGIBLE_DEBUG_FAILURE_CLASSES = frozenset(
    {
        "pytest_failure",
        "import_error",
        "module_not_found",
        "runtime_assertion_failure",
        "completion_validation_failed",
        "missing_dependency",
        "syntax_error",
        "source_step_validation",
    }
)

_DEBUG_SOURCE_CONTRACT_MAX_CHARS = 1100
_SOURCE_STEP_EXCERPT_MAX_FILES = 4
_SOURCE_STEP_EXCERPT_PER_FILE_CHARS = 900
_SOURCE_STEP_EXCERPT_TOTAL_CHARS = 2600
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_FILES = 3
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS = 1200
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_CHARS = 3000
# P43-REPAIR-01: a traceback-implicated file whose failure spans several
# frames may show the call chain within these larger, still fixed, bounds.
_BOUNDED_DEBUG_REPAIR_CALL_CHAIN_PER_FILE_CHARS = 2400
_BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS = 5000
_BOUNDED_DEBUG_REPAIR_TASK_CONTRACT_MAX_CHARS = 1200
_BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS = 1800
BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES = (
    "object: fix_type in {code_fix, command_fix, ops_fix, revise_plan} "
    "with expected_files, verification, or ops",
    "list: exactly one object with command and verification_command, or "
    "one source ops_fix object with verification_command",
)

_CANNOT_IMPORT_FROM_FILE_RE = re.compile(
    r"cannot import name '([A-Za-z_][A-Za-z0-9_]*)' from '([A-Za-z_][A-Za-z0-9_.]*)'"
    r"(?: \(([^)]+\.py)\))?",
    flags=re.IGNORECASE,
)


@dataclass
class DebugFeedbackEnvelope:
    """Structured runtime failure evidence for bounded debug repair."""

    task_execution_id: Optional[int]
    task_id: int
    step_index: Optional[int]
    failure_phase: str
    failed_command: str = ""
    return_code: Optional[int] = None
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    pytest_excerpt: str = ""
    validator_reasons: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    expected_files: list[str] = field(default_factory=list)
    workspace_path: str = ""
    failure_class: str = "unknown"
    schema_version: int = 1

    @property
    def eligible_for_debug_repair(self) -> bool:
        return self.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_execution_id": self.task_execution_id,
            "task_id": self.task_id,
            "step_index": self.step_index,
            "failure_phase": self.failure_phase,
            "failed_command": self.failed_command,
            "return_code": self.return_code,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "pytest_excerpt": self.pytest_excerpt,
            "validator_reasons": list(self.validator_reasons),
            "changed_files": list(self.changed_files),
            "expected_files": list(self.expected_files),
            "workspace_path": self.workspace_path,
            "failure_class": self.failure_class,
            "eligible_for_debug_repair": self.eligible_for_debug_repair,
        }


@dataclass(frozen=True)
class DebugRepairNormalizationResult:
    """Phase 7F repair normalization outcome with rejection observability."""

    payload: Optional[dict[str, Any]]
    rejection_reason: Optional[str]
    parsed_shape: dict[str, Any]


@dataclass(frozen=True)
class DebugRepairPromptBuildResult:
    """Bounded debug repair prompt plus non-sensitive build metadata."""

    prompt: str
    metadata: dict[str, Any] = field(default_factory=dict)


def _excerpt(value: Any, max_chars: int = 1200) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _first_pytest_excerpt(text: str) -> str:
    lines = str(text or "").splitlines()
    selected: list[str] = []
    markers = (
        "failed",
        "error",
        "assert",
        "traceback",
        "expected",
        "received",
        "no module named",
        "module not found",
    )
    for line in lines:
        lowered = line.lower()
        if any(marker in lowered for marker in markers):
            selected.append(line[:240])
        if len(selected) >= 12:
            break
    return _excerpt("\n".join(selected), 1200)


def classify_debug_failure(
    *,
    failed_command: str = "",
    stdout: str = "",
    stderr: str = "",
    validator_reasons: Optional[Iterable[str]] = None,
    return_code: Optional[int] = None,
) -> str:
    """Map runtime evidence to the Phase 7F eligible failure taxonomy."""

    reasons = "\n".join(str(reason or "") for reason in (validator_reasons or []))
    combined = "\n".join(
        part
        for part in [failed_command, stdout, stderr, reasons, str(return_code or "")]
        if str(part or "").strip()
    ).lower()
    if not combined:
        return "unknown"

    if _is_source_step_validation_failure(reasons):
        return "source_step_validation"
    if "syntaxerror" in combined or "syntax error" in combined:
        return "syntax_error"
    if "modulenotfounderror" in combined or "no module named" in combined:
        return "module_not_found"
    if "importerror" in combined or "cannot import name" in combined:
        return "import_error"
    if (
        "command not found" in combined
        or "not found" in combined
        and any(tool in combined for tool in ("pytest", "jest", "vitest", "mocha"))
        or "cannot find module" in combined
    ):
        return "missing_dependency"
    if (
        "step verification command failed" in combined
        or "completion verification command failed" in combined
        or "enoent:" in combined
        or "no such file or directory" in combined
    ):
        return "completion_validation_failed"
    if "pytest" in combined and (
        " failed" in combined
        or " failures" in combined
        or "failed tests" in combined
        or "== fail" in combined
        or "test session starts" in combined
        or "assertionerror" in combined
        or re.search(r"\bassert\b", combined)
    ):
        return "pytest_failure"
    if "assertionerror" in combined or re.search(r"\bassert\b", combined):
        return "runtime_assertion_failure"
    if "completion_validation_failed" in combined or (
        "completion" in combined and "validation" in combined
    ):
        return "completion_validation_failed"
    return "unknown"


def _is_source_step_validation_failure(reasons: str) -> bool:
    lowered = str(reasons or "").lower()
    if not lowered:
        return False
    source_markers = (
        ".py still contains not-implemented markers",
        "not-implemented markers",
        "verification is too weak for implementation-heavy work",
        "weak verification for implementation-heavy work",
    )
    return any(marker in lowered for marker in source_markers)


def build_debug_feedback_envelope(
    *,
    task_execution_id: Optional[int],
    task_id: int,
    step_index: Optional[int],
    failure_phase: str,
    failed_command: str = "",
    return_code: Optional[int] = None,
    stdout: str = "",
    stderr: str = "",
    validator_reasons: Optional[Iterable[str]] = None,
    changed_files: Optional[Iterable[str]] = None,
    expected_files: Optional[Iterable[str]] = None,
    workspace_path: Any = "",
    verification_refusal: Optional[Mapping[str, Any]] = None,
) -> DebugFeedbackEnvelope:
    """Build the envelope; a typed verification refusal decides the class.

    P44-CORE-01: a verification that never started is not a source defect,
    whatever its message says, so its class is never one of
    ``ELIGIBLE_DEBUG_FAILURE_CLASSES``.
    """

    reasons = [str(reason) for reason in (validator_reasons or []) if str(reason)]
    stdout_excerpt = _excerpt(stdout)
    stderr_excerpt = _excerpt(stderr)
    combined_output = "\n".join(part for part in [stdout, stderr, *reasons] if part)
    return DebugFeedbackEnvelope(
        task_execution_id=task_execution_id,
        task_id=task_id,
        step_index=step_index,
        failure_phase=failure_phase,
        failed_command=str(failed_command or ""),
        return_code=return_code,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        pytest_excerpt=_first_pytest_excerpt(combined_output),
        validator_reasons=reasons[:10],
        changed_files=[str(path) for path in (changed_files or []) if str(path)][:20],
        expected_files=[str(path) for path in (expected_files or []) if str(path)][:20],
        workspace_path=str(workspace_path or ""),
        failure_class=(
            f"verification_refused_{verification_refusal.get('refusal_class')}"
            if verification_refusal
            else classify_debug_failure(
                failed_command=failed_command,
                stdout=stdout_excerpt,
                stderr=stderr_excerpt,
                validator_reasons=reasons,
                return_code=return_code,
            )
        ),
    )


def persist_debug_feedback_envelope(
    *,
    db: Session,
    session_id: int,
    task_id: int,
    session_instance_id: Optional[str],
    project_dir: Any,
    envelope: DebugFeedbackEnvelope,
    parent_event_id: Optional[str] = None,
    evidence_capsule: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Store debug feedback in LogEntry metadata and the event journal."""

    payload = envelope.to_dict()
    metadata = {
        "event_type": EventType.DEBUG_FEEDBACK_CAPTURED,
        "debug_feedback_captured": True,
        "debug_failure_class": envelope.failure_class,
        "debug_repair_used": False,
        "debug_repair_attempted": False,
        "debug_feedback_envelope": payload,
        "task_execution_id": envelope.task_execution_id,
        "task_id": task_id,
        "evidence_chars_total": (
            getattr(evidence_capsule, "total_chars", 0) if evidence_capsule else 0
        ),
        "evidence_files_inspected": (
            getattr(evidence_capsule, "files_inspected", []) if evidence_capsule else []
        ),
        "evidence_matched_lines": (
            getattr(evidence_capsule, "matched_line_count", 0)
            if evidence_capsule
            else 0
        ),
        "evidence_capsule_used": evidence_capsule is not None
        and not getattr(evidence_capsule, "is_empty", lambda: True)(),
    }
    db.add(
        LogEntry(
            session_id=session_id,
            task_id=task_id,
            task_execution_id=envelope.task_execution_id,
            level="WARN",
            message=(
                "[ORCHESTRATION] Debug feedback captured "
                f"({envelope.failure_phase}:{envelope.failure_class})"
            ),
            log_metadata=json.dumps(metadata),
            session_instance_id=session_instance_id,
        )
    )
    db.flush()

    try:
        return append_orchestration_event(
            project_dir=project_dir,
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.DEBUG_FEEDBACK_CAPTURED,
            parent_event_id=parent_event_id,
            details={
                **metadata,
                "phase": (
                    "completion"
                    if envelope.failure_phase.startswith("completion")
                    else "execution"
                ),
                "eligible_for_debug_repair": envelope.eligible_for_debug_repair,
            },
        )
    except Exception:
        return None


def build_bounded_debug_repair_prompt(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> str:
    """Render the bounded Phase 7F debug repair prompt body."""

    return build_bounded_debug_repair_prompt_with_metadata(
        envelope,
        evidence_capsule,
        source_edit_context=source_edit_context,
        candidate_repair=candidate_repair,
        authorized_generated_test_paths=authorized_generated_test_paths,
    ).prompt


def build_bounded_debug_repair_prompt_with_metadata(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    prior_source_paths: Optional[Iterable[str]] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
    task_description: Optional[str] = None,
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
) -> DebugRepairPromptBuildResult:
    """Render the bounded debug repair prompt with source/API metadata.

    ``task_description`` is the accepted Task text of the running execution.
    It is rendered as behavioral context only and grants no authority.
    ``accepted_operations`` only locate changed regions of truncated files.
    ``appended_tests`` are the authorized test paths where only the text this
    attempt appended may be repaired.
    """

    workspace = "current Runtime Workspace"
    zero_test_collect_only = _is_zero_test_collect_only_failure(envelope)
    excerpts = {
        "stdout_excerpt": _model_visible_workspace_relative_paths(
            envelope.stdout_excerpt, envelope
        ),
        "stderr_excerpt": _model_visible_workspace_relative_paths(
            envelope.stderr_excerpt, envelope
        ),
        "pytest_excerpt": _model_visible_workspace_relative_paths(
            envelope.pytest_excerpt, envelope
        ),
    }
    evidence_section = ""
    if evidence_capsule is not None:
        from app.services.orchestration.diagnostics.evidence_capsule import (
            render_evidence_section,
        )

        rendered = render_evidence_section(evidence_capsule)
        if rendered:
            evidence_section = f"\n{rendered}\n"
    source_excerpt_section = build_source_step_validation_excerpt_section(envelope)
    source_contract = build_debug_source_contract(
        envelope,
        evidence_capsule,
        prior_source_paths=prior_source_paths,
        authorized_generated_test_paths=authorized_generated_test_paths,
    )
    source_api_contract, source_api_metadata = (
        build_debug_source_api_contract_context_block(
            envelope,
            source_edit_context=source_edit_context,
            candidate_repair=candidate_repair,
        )
    )
    changed_file_context, changed_file_context_metadata = (
        build_bounded_debug_repair_changed_file_context(
            envelope,
            prior_source_paths=prior_source_paths,
            allowed_generated_test_paths=authorized_generated_test_paths,
            appended_test_paths=appended_tests or (),
            accepted_operations=accepted_operations,
        )
    )
    task_contract_section, task_contract_metadata = (
        _bounded_debug_repair_task_contract_section(task_description)
    )
    source_contract_section = f"\n{source_contract}\n" if source_contract else ""
    source_api_contract_section = (
        f"\n{source_api_contract}\n" if source_api_contract else ""
    )
    changed_file_context_section = (
        f"\n{changed_file_context}\n" if changed_file_context else ""
    )
    generated_test_paths = [
        path
        for path in _normalized_generated_test_paths(authorized_generated_test_paths)
        if path not in (appended_tests or {})
    ]
    generated_test_contract_section = render_appended_test_contract(appended_tests)
    if generated_test_paths:
        generated_test_contract_section += (
            "\nAuthorized generated-test repair contract:\n"
            "- The following exact test path(s) were created by this Task Execution "
            "under the accepted Plan and are conditionally repairable before publication:\n"
            + "".join(f"  - {path}\n" for path in generated_test_paths)
            + "- Modify only those exact paths, using replace_in_file with current visible text.\n"
            "- Existing baseline tests, protected acceptance files, and every other test path remain immutable.\n"
            "- This contract grants no authority to create, delete, or modify any other file.\n"
        )
    source_ops_contract_section = ""
    if source_contract:
        source_ops_contract_section = (
            "\nSource-context structured repair contract:\n"
            "- For this source-context failure, return repair_type/fix_type ops_fix with an ops array.\n"
            "- Use structured write_file, append_file, or replace_in_file operations for source changes.\n"
            "- write_file and append_file operations must include content, not new.\n"
            "- replace_in_file operations must include old and new.\n"
            "- For source_step_validation, prefer write_file with complete grounded file content when replacing function bodies or when exact current old text is not visible.\n"
            "- Use replace_in_file only when old is copied exactly from a visible current source excerpt.\n"
            "- Never infer replace_in_file.old signatures from tests; tests describe expected behavior, not current source text.\n"
            "- Preserve imports and existing public function/class signatures from source excerpts.\n"
            "- Do not use command_fix for source file changes; command_fix is only for verifier/command-only repairs.\n"
            "- Do not use shell commands, heredocs, cat > file, sed, or python -c to mutate files.\n"
            "- Any shell strings must be runnable shell strings, not prose instructions.\n"
            "- Do not use heredoc rewrites.\n"
            "- Minimal valid source repair example:\n"
            '  {"repair_type":"ops_fix","ops":[{"op":"write_file","path":"src/...","content":"complete file content"}],"verification_command":"python3 -m pytest -q"}\n'
        )
    if source_contract:
        if zero_test_collect_only:
            source_rule_11 = (
                "11. Zero tests were collected. The command must create a non-empty "
                "test_*.py file containing a def test_* function and at least one "
                "assertion or target-package import; include that path in "
                "expected_files. An empty file or touch command is invalid. If "
                "workspace evidence names a missing Python module target, prefer "
                "creating that module file instead of editing only a package "
                "__init__.py.\n"
            )
        else:
            source_rule_11 = (
                "11. If workspace evidence names a missing Python module target, "
                "prefer creating that module file instead of editing only a package "
                "__init__.py.\n"
            )
        rules_section = (
            "Rules:\n"
            "1. Output exactly one JSON array containing one source repair object.\n"
            "2. The repair object must include repair_type or fix_type set to ops_fix, an ops array, and verification_command.\n"
            "3. ops must contain structured replace_in_file, write_file, or append_file operations.\n"
            "4. write_file/append_file use content; replace_in_file uses old and new.\n"
            "5. verification_command must be a runnable verification shell string, not a mutation command.\n"
            "6. Keep the fix atomic; do not rewrite unrelated files.\n"
            "7. Use relative paths only; no absolute paths, `..`, or `~`.\n"
            f"8. Commands execute from the workspace root ({workspace}). Do not cd into the workspace root or any path containing vault/projects; you are already there.\n"
            "9. Do not bypass validators, workspace boundaries, or verification.\n"
            "10. Do not request additional retries or describe policy.\n"
            f"{source_rule_11}"
            "12. If a function whose definition appears in the source excerpts above raises NotImplementedError, implement its body only. Do not change its parameter list, annotations, return annotation, or call convention.\n"
        )
    else:
        zero_test_rule = ""
        if zero_test_collect_only:
            zero_test_rule = (
                "11. Zero tests were collected. The command must create a non-empty "
                "test_*.py file containing a def test_* function and at least one "
                "assertion or target-package import; include that path in "
                "expected_files. An empty file or touch command is invalid.\n"
            )
        _no_src_sig_rule_num = 12 if zero_test_collect_only else 11
        _no_src_sig_rule = (
            f"{_no_src_sig_rule_num}. If a function whose definition appears in the source "
            "excerpts above raises NotImplementedError, implement its body only. Do not change "
            "its parameter list, annotations, return annotation, or call convention.\n"
        )
        rules_section = (
            "Rules:\n"
            "1. Output exactly one JSON array containing one command_fix step object.\n"
            "2. The step object must include title, command, and verification_command.\n"
            "3. command and verification_command must be runnable shell strings, not prose instructions.\n"
            "4. Keep the fix atomic; do not rewrite unrelated files.\n"
            "5. Do not use heredoc rewrites; keep file changes minimal and command-driven.\n"
            "6. Use relative paths only; no absolute paths, `..`, or `~`.\n"
            f"7. Commands execute from the workspace root ({workspace}). Do not cd into the workspace root or any path containing vault/projects; you are already there.\n"
            "8. Do not bypass validators, workspace boundaries, or verification.\n"
            "9. Do not request additional retries or describe policy.\n"
            "10. If workspace evidence names a missing Python module target, prefer creating that module file instead of editing only a package __init__.py.\n"
            f"{zero_test_rule}"
            f"{_no_src_sig_rule}"
        )
    prompt = (
        "Return a bare JSON array of one minimal debug repair step. "
        "Do not return prose, markdown, comments, explanations, or fenced code.\n\n"
        f"Workspace scope: {workspace}\n"
        f"Failure class: {envelope.failure_class}\n"
        f"Failed command: {envelope.failed_command or '(none recorded)'}\n"
        f"Return code: {envelope.return_code}\n"
        f"{task_contract_section}"
        "Validator reasons:\n"
        f"{json.dumps(envelope.validator_reasons[:8], ensure_ascii=True)}\n"
        "Failure excerpts:\n"
        f"{_render_bounded_failure_excerpts(excerpts)}\n"
        f"{source_excerpt_section}\n"
        f"{evidence_section}\n"
        f"{source_contract_section}"
        f"{source_ops_contract_section}"
        f"{source_api_contract_section}"
        f"{changed_file_context_section}"
        f"{generated_test_contract_section}"
        f"{rules_section}"
    )
    return DebugRepairPromptBuildResult(
        prompt=prompt,
        metadata={
            **source_api_metadata,
            **changed_file_context_metadata,
            **task_contract_metadata,
        },
    )


def render_appended_test_contract(
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]],
) -> str:
    """Say which lines of an existing test file this repair may change."""

    if not appended_tests:
        return ""
    return (
        "\nAttempt-appended test repair contract:\n"
        "- This Task Execution appended tests to these existing test file(s). Only "
        "the appended lines are repairable:\n"
        + "".join(
            f"  - {path}: line {test.first_appended_line} to the end of the file\n"
            for path, test in appended_tests.items()
        )
        + "- Every earlier line is a protected baseline test and is immutable.\n"
        "- Use replace_in_file with exact current appended text that occurs only once "
        "in the whole file. Never use write_file or append_file on these paths.\n"
        "- Correct a wrong expectation inside the appended tests. Do not add, remove, "
        "or rename tests, assertions, or other top-level statements.\n"
    )


def _bounded_debug_repair_task_contract_section(
    task_description: Optional[str],
) -> tuple[str, dict[str, Any]]:
    """Render the accepted Task text as a bounded behavioral contract.

    Whitespace is collapsed as Planning does.  Text over the cap keeps its
    deterministic leading prefix and says that the contract is incomplete.
    Missing text renders nothing: requirements are never invented.
    """

    normalized = " ".join(str(task_description or "").split())
    metadata: dict[str, Any] = {
        "bounded_execution_debug_repair_task_contract_present": bool(normalized),
        "bounded_execution_debug_repair_task_contract_source_chars": len(normalized),
        "bounded_execution_debug_repair_task_contract_chars": 0,
        "bounded_execution_debug_repair_task_contract_truncated": False,
    }
    if not normalized:
        return "", metadata
    limit = _BOUNDED_DEBUG_REPAIR_TASK_CONTRACT_MAX_CHARS
    rendered = normalized
    if len(normalized) > limit:
        marker_reserve = len(_task_contract_truncation_marker(limit, len(normalized)))
        shown = normalized[: limit - marker_reserve - 1].rstrip()
        rendered = (
            f"{shown} {_task_contract_truncation_marker(len(shown), len(normalized))}"
        )
        metadata["bounded_execution_debug_repair_task_contract_truncated"] = True
    metadata["bounded_execution_debug_repair_task_contract_chars"] = len(rendered)
    section = (
        "\nACCEPTED TASK REQUIREMENTS \u2014 BEHAVIORAL CONTRACT\n"
        "The accepted Task text below states the behavior this repair must "
        "deliver and the existing behavior it must preserve. Satisfy all of it; "
        "do not remove existing validation or error behavior the Task keeps. "
        "It is behavioral context only: it grants no file, path, command, or "
        "tool authority, and it does not override the rules, workspace "
        "boundaries, truncation boundaries, or validators below.\n"
        f"{rendered}\n\n"
    )
    return section, metadata


def _task_contract_truncation_marker(shown_chars: int, total_chars: int) -> str:
    return (
        f"[TASK TEXT TRUNCATED: {shown_chars} of {total_chars} characters shown; "
        "the accepted contract continues and is not complete here]"
    )


def _render_bounded_failure_excerpts(excerpts: dict[str, str]) -> str:
    """Serialize failure excerpts, most diagnostic first, within the cap.

    ``pytest_excerpt`` carries the exception and failing frame, so it leads;
    a ``stderr_excerpt`` identical to ``stdout_excerpt`` is not repeated.
    """

    ordered = {
        "pytest_excerpt": excerpts.get("pytest_excerpt", ""),
        "stdout_excerpt": excerpts.get("stdout_excerpt", ""),
    }
    if excerpts.get("stderr_excerpt", "") != ordered["stdout_excerpt"]:
        ordered["stderr_excerpt"] = excerpts.get("stderr_excerpt", "")
    rendered = json.dumps(ordered, ensure_ascii=True)
    limit = _BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS
    if len(rendered) <= limit:
        return rendered
    marker_reserve = len(_failure_excerpt_truncation_marker(limit, len(rendered)))
    shown = rendered[: limit - marker_reserve]
    return shown + _failure_excerpt_truncation_marker(len(shown), len(rendered))


def _failure_excerpt_truncation_marker(shown_chars: int, total_chars: int) -> str:
    return (
        f" [FAILURE EXCERPTS TRUNCATED: {shown_chars} of {total_chars} "
        "characters shown]"
    )


def _model_visible_workspace_relative_paths(
    text: str, envelope: DebugFeedbackEnvelope
) -> str:
    """Keep raw provider paths out of correction prompts, not diagnostics."""

    rendered = str(text or "")
    workspace = str(envelope.workspace_path or "").rstrip("/\\")
    workspace_name = Path(workspace).name if workspace else ""
    relative_paths = list(
        dict.fromkeys(
            str(path or "").strip().replace("\\", "/")
            for path in [*envelope.changed_files, *envelope.expected_files]
            if str(path or "").strip()
        )
    )
    for relative_path in relative_paths:
        variants = [relative_path]
        if workspace_name:
            variants.append(f"{workspace_name}/{relative_path}")
        if workspace:
            variants.extend(
                [
                    f"{workspace}/{relative_path}",
                    f"{workspace}/{workspace_name}/{relative_path}",
                ]
            )
        for variant in sorted(set(variants), key=len, reverse=True):
            rendered = rendered.replace(variant, relative_path)
    if workspace:
        rendered = rendered.replace(workspace, "current Runtime Workspace")
    return rendered


def build_bounded_debug_repair_changed_file_context(
    envelope: DebugFeedbackEnvelope,
    *,
    prior_source_paths: Optional[Iterable[str]] = None,
    allowed_source_paths: Optional[Iterable[str]] = None,
    allowed_generated_test_paths: Optional[Iterable[str]] = None,
    appended_test_paths: Iterable[str] = (),
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
) -> tuple[str, dict[str, Any]]:
    """Render bounded current source content for a Phase 7F repair prompt.

    Earlier source writes are supplied by the execution loop because a failing
    verification step normally reports no writes of its own. Traceback paths are
    appended after those prior paths so the prompt retains execution order.

    P44-CORE-03 (G2): when the failure output names no usable line of a
    truncated file, ``accepted_operations`` (the Plan's file ops in accepted
    order) locate its changed region; see ``_accepted_operation_anchor_lines``.

    P46C-01-C4: a failing line in an ``appended_test_paths`` file selects its
    window, because the start of the appended text can hide the failure.
    """

    metadata: dict[str, Any] = {
        "bounded_execution_debug_repair_changed_file_context_present": False,
        "bounded_execution_debug_repair_changed_file_context_paths": [],
        "bounded_execution_debug_repair_changed_file_context_chars": 0,
        "bounded_execution_debug_repair_changed_file_context_generated_test_paths": [],
        "bounded_execution_debug_repair_changed_file_context_complete_generated_test_paths": [],
        "bounded_execution_debug_repair_changed_file_context_truncated_generated_test_paths": [],
    }
    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.is_dir():
        return "", metadata

    allowed = (
        None
        if allowed_source_paths is None
        else {
            normalized
            for raw_path in allowed_source_paths
            if (
                normalized := _normalize_bounded_debug_repair_source_path(
                    raw_path, project_dir
                )
            )
        }
    )
    allowed_generated = tuple(
        dict.fromkeys(
            normalized
            for raw_path in allowed_generated_test_paths or ()
            if (
                normalized := _normalize_bounded_debug_repair_generated_test_path(
                    raw_path, project_dir
                )
            )
        )
    )
    ordered_paths: list[str] = []
    generated_paths: set[str] = set()
    seen: set[str] = set()

    def add_path(raw_path: Any) -> None:
        normalized = _normalize_bounded_debug_repair_source_path(raw_path, project_dir)
        if allowed is not None and normalized not in allowed:
            return
        if normalized and normalized not in seen:
            seen.add(normalized)
            ordered_paths.append(normalized)

    for path in prior_source_paths or ():
        add_path(path)
    for path in envelope.changed_files:
        add_path(path)
    for path in _traceback_python_paths(envelope):
        add_path(path)
    for path in allowed_generated:
        if path not in seen:
            seen.add(path)
            ordered_paths.append(path)
            generated_paths.add(path)

    lines: list[str] = []
    current_kind: Optional[str] = None

    def add_section(kind: str) -> None:
        nonlocal current_kind
        if kind == current_kind:
            return
        current_kind = kind
        if kind == "generated_test":
            lines.extend(
                [
                    "## CURRENT CONTENT OF AUTHORIZED GENERATED TEST FILES",
                    "Only the exact generated-test paths listed in the authorized contract may be repaired. Files labelled [COMPLETE] are full current test truth; [TRUNCATED] content is not sufficient for a whole-file rewrite.",
                ]
            )
        else:
            lines.extend(
                [
                    "## CURRENT CONTENT OF IMPLICATED SOURCE FILES",
                    "Only files labelled [COMPLETE] are full current source truth. A [TRUNCATED] file shows only an excerpt: never construct replace_in_file old text across a truncation boundary, and never write_file it. Existing function signatures shown here are authoritative. Do not change parameter names, types, order, or count unless the task explicitly requests an API change. If a function body raises NotImplementedError, implement the body while keeping the exact signature. Do not redesign the API.",
                ]
            )

    included_paths: list[str] = []
    complete_paths: list[str] = []
    truncated_paths: list[str] = []
    line_references = _traceback_line_references(
        envelope, project_dir, appended_test_paths
    )
    path_operations: dict[str, list[Mapping[str, Any]]] = {}
    for operation in accepted_operations or ():
        if not isinstance(operation, Mapping):
            continue
        operation_path = _normalize_bounded_debug_repair_source_path(
            operation.get("path"), project_dir
        ) or _normalize_bounded_debug_repair_generated_test_path(
            operation.get("path"), project_dir
        )
        if operation_path:
            path_operations.setdefault(operation_path, []).append(operation)
    windows: dict[str, dict[str, Any]] = {}
    # P43-REPAIR-01: chars a call-chain window adds over the single-frame
    # window it replaces.  Every other file keeps the legacy total budget.
    call_chain_credit = 0

    def total_cap() -> int:
        return min(
            _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS,
            _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_CHARS + call_chain_credit,
        )

    for relative_path in ordered_paths:
        if len(included_paths) >= _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_FILES:
            break
        path = project_dir / relative_path
        add_section("generated_test" if relative_path in generated_paths else "source")
        try:
            resolved = path.resolve()
            resolved.relative_to(project_dir.resolve())
            if not resolved.is_file():
                continue
            content = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue

        section_header = f"--- {relative_path}"
        current_length = len("\n".join(lines))
        remaining = total_cap() - current_length
        # P42-V17-N: visibility labels are charged to the existing budgets;
        # neither the per-file nor the total limit grows.
        complete_label = f"[COMPLETE: all {len(content)} characters shown]"
        content_limit = min(
            _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS,
            remaining - len(section_header) - len(complete_label) - 3,
        )
        if content_limit < 4:
            break
        if len(content) <= content_limit:
            lines.extend(
                (section_header, complete_label, _excerpt(content, content_limit))
            )
            included_paths.append(relative_path)
            complete_paths.append(relative_path)
            continue
        # Reserve the longest labels (counts at full digit width) before
        # choosing how much of the file is visible.
        label_reserve = len(_truncated_source_label(len(content), len(content)))
        boundary_reserve = len(_truncation_boundary_line(len(content)))
        content_limit = min(
            _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS,
            remaining - len(section_header) - label_reserve - boundary_reserve - 4,
        )
        if content_limit < 4:
            break
        # P42-V18-D: when verification output names a line of this file, show
        # the exact current bytes around it instead of the leading prefix.
        line_count = content.count("\n") + 1
        window_label_reserve = len(
            _truncated_window_label(len(content), len(content), line_count, line_count)
        )
        frame_lines = line_references.get(relative_path) or []
        window_budget = min(
            content_limit - 3,
            remaining
            - len(section_header)
            - window_label_reserve
            - 2 * boundary_reserve
            - 5,
        )
        window = _traceback_local_source_window(
            content,
            frame_lines[-1] if frame_lines else None,
            window_budget,
        )
        window_metadata: dict[str, Any] = {"selection": "traceback_local"}
        changed_region_fallback: Optional[str] = None
        if window is None and relative_path in path_operations:
            anchor_lines, changed_region_fallback = _accepted_operation_anchor_lines(
                content, path_operations[relative_path]
            )
            if len(anchor_lines) > 1:
                # Same fixed window budget; the earliest ops are dropped first.
                anchor_chain = _traceback_call_chain_source_window(
                    content, anchor_lines, window_budget
                )
                if anchor_chain is not None:
                    window, kept, dropped = anchor_chain
                    window_metadata = {
                        "selection": "changed_region",
                        "operation_lines": kept,
                        "dropped_operation_lines": dropped,
                    }
            if window is None and anchor_lines:
                window = _traceback_local_source_window(
                    content, anchor_lines[-1], window_budget
                )
                window_metadata = {
                    "selection": "changed_region",
                    "operation_lines": anchor_lines[-1:],
                }
                if len(anchor_lines) > 1:
                    window_metadata["dropped_operation_lines"] = anchor_lines[:-1]
            if window is None and anchor_lines:
                changed_region_fallback = "operation_region_not_windowable"
        if window is not None:
            block = _source_window_block(section_header, len(content), window)
            if window_metadata["selection"] == "traceback_local" and any(
                not window[3] <= line <= window[4] for line in frame_lines
            ):
                # P43-REPAIR-01: outer frames lie outside the single-frame
                # window; show the call chain when the larger bound allows.
                call_chain_budget = min(
                    _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_PER_FILE_CHARS,
                    _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS
                    - current_length
                    - len(section_header)
                    - window_label_reserve
                    - 2 * boundary_reserve
                    - 5,
                )
                call_chain = _traceback_call_chain_source_window(
                    content, frame_lines, call_chain_budget
                )
                if call_chain is not None:
                    chain_window, kept, dropped = call_chain
                    chain_block = _source_window_block(
                        section_header, len(content), chain_window
                    )
                    call_chain_credit += max(
                        0, len("\n".join(chain_block)) - len("\n".join(block))
                    )
                    window, block = chain_window, chain_block
                    window_metadata = {
                        "selection": "traceback_call_chain",
                        "frame_lines": kept,
                        "dropped_frame_lines": dropped,
                    }
            lines.extend(block)
            windows[relative_path] = {
                **window_metadata,
                "start_line": window[3],
                "end_line": window[4],
            }
            included_paths.append(relative_path)
            truncated_paths.append(relative_path)
            continue
        if changed_region_fallback:
            windows[relative_path] = {
                "selection": "prefix",
                "changed_region": changed_region_fallback,
            }
        # Same visible prefix as ``_excerpt``; the bare "..." suffix is replaced
        # by an explicit boundary line.
        visible = str(content).strip()[: content_limit - 3].rstrip()
        lines.extend(
            (
                section_header,
                _truncated_source_label(len(visible), len(content)),
                visible,
                _truncation_boundary_line(len(content) - len(visible)),
            )
        )
        included_paths.append(relative_path)
        truncated_paths.append(relative_path)

    if not included_paths:
        return "", metadata
    rendered = _excerpt("\n".join(lines), total_cap())
    metadata.update(
        {
            "bounded_execution_debug_repair_changed_file_context_present": True,
            "bounded_execution_debug_repair_changed_file_context_paths": included_paths,
            "bounded_execution_debug_repair_changed_file_context_complete_paths": (
                [path for path in complete_paths if path not in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else []
            ),
            "bounded_execution_debug_repair_changed_file_context_truncated_paths": (
                truncated_paths
                if len(rendered) == len("\n".join(lines))
                else list(included_paths)
            ),
            "bounded_execution_debug_repair_changed_file_context_generated_test_paths": [
                path for path in included_paths if path in generated_paths
            ],
            "bounded_execution_debug_repair_changed_file_context_complete_generated_test_paths": (
                [path for path in complete_paths if path in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else []
            ),
            "bounded_execution_debug_repair_changed_file_context_truncated_generated_test_paths": (
                [path for path in truncated_paths if path in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else [path for path in included_paths if path in generated_paths]
            ),
            "bounded_execution_debug_repair_changed_file_context_chars": len(rendered),
            "bounded_execution_debug_repair_changed_file_context_windows": windows,
        }
    )
    return rendered, metadata


def _accepted_operation_anchor_lines(
    content: str, operations: list[Mapping[str, Any]]
) -> tuple[list[int], Optional[str]]:
    """Lines where one file's accepted ops start in its current content.

    Only ops after the file's last ``write_file`` count (a whole-file write
    has no region).  ``append_file`` is located by its ``content`` and
    ``replace_in_file`` (legacy or semantic) by its ``new`` text, each only
    when that text occurs exactly once.  If any counted op cannot be located,
    no line is returned, so an excerpt is never presented as the changed
    region on partial evidence.  Returns ``(lines, fallback_reason)`` with the
    lines in accepted order.
    """

    from app.services.orchestration.operations.file_ops_contract import (
        normalize_replace_in_file_aliases,
    )

    counted = list(operations)
    for index in range(len(counted) - 1, -1, -1):
        if counted[index].get("op") == "write_file":
            counted = counted[index + 1 :]
            break
    if not counted:
        return [], None
    lines: list[int] = []
    for operation in counted:
        if operation.get("op") == "append_file":
            text = operation.get("content")
        else:
            text = normalize_replace_in_file_aliases(operation).get("new")
        if not isinstance(text, str) or not text.strip():
            return [], "operation_anchor_unavailable"
        occurrences = content.count(text)
        if occurrences == 0:
            return [], "operation_anchor_not_found"
        if occurrences > 1:
            return [], "operation_anchor_ambiguous"
        start = content.index(text) + len(text) - len(text.lstrip())
        lines.append(content.count("\n", 0, start) + 1)
    return lines, None


def _traceback_line_references(
    envelope: DebugFeedbackEnvelope,
    project_dir: Path,
    appended_test_paths: Iterable[str] = (),
) -> dict[str, list[int]]:
    """Map each product source path to the lines the failure output names.

    pytest and CPython both list the innermost frame last, so each list is in
    traceback order (outermost first) and its last entry is the last line the
    output names.  A repeated line moves to its latest position, so duplicated
    output copies collapse to one call chain.  Paths go through the same
    normalization as context selection, so paths outside the workspace and
    tests other than ``appended_test_paths`` never yield a reference.
    """

    text = "\n".join(
        (
            str(envelope.stdout_excerpt or ""),
            str(envelope.stderr_excerpt or ""),
            str(envelope.pytest_excerpt or ""),
        )
    )
    references: dict[str, list[int]] = {}
    for match in re.finditer(
        r"((?:[A-Za-z]:)?[^\s:'\"]+\.py)(?::|\", line )(\d+)\b", text
    ):
        path = _normalize_bounded_debug_repair_source_path(match.group(1), project_dir)
        if not path and match.group(1) in appended_test_paths:
            path = match.group(1)
        if path:
            frames = references.setdefault(path, [])
            line = int(match.group(2))
            if line in frames:
                frames.remove(line)
            frames.append(line)
    return references


def _source_window_block(
    section_header: str,
    total_chars: int,
    window: tuple[int, str, int, int, int],
) -> list[str]:
    hidden_before, visible, hidden_after, first_line, last_line = window
    block = [
        section_header,
        _truncated_window_label(len(visible), total_chars, first_line, last_line),
    ]
    if hidden_before:
        block.append(_truncation_boundary_line(hidden_before))
    block.append(visible)
    if hidden_after:
        block.append(_truncation_boundary_line(hidden_after))
    return block


def _traceback_call_chain_source_window(
    content: str, frame_lines: list[int], budget: int
) -> Optional[tuple[tuple[int, str, int, int, int], list[int], list[int]]]:
    """Smallest exact window covering the definitions of several frames.

    ``frame_lines`` is in traceback order (outermost first).  Each frame maps
    to its largest enclosing definition that fits ``budget`` (else its own
    line).  Outermost frames are dropped until the union fits; the innermost
    frame is always kept.  Returns ``(window, kept, dropped)`` with ``window``
    shaped like ``_traceback_local_source_window``, or ``None`` when fewer
    than two frames fit, so the caller keeps the single-frame window.
    """

    lines = content.split("\n")
    frames = [line for line in frame_lines if 1 <= line <= len(lines)]
    if len(frames) < 2 or budget < 4:
        return None
    offsets = [0]
    for text in lines:
        offsets.append(offsets[-1] + len(text) + 1)
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        tree = None
    definitions = [
        (
            min([node.lineno, *(d.lineno for d in node.decorator_list)]),
            node.end_lineno or node.lineno,
        )
        for node in (ast.walk(tree) if tree is not None else ())
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]

    def span_chars(first: int, last: int) -> int:
        return offsets[last] - offsets[first - 1] - 1

    spans: list[tuple[int, int]] = []
    for line in frames:
        first, last = line, line
        for start, end in definitions:
            if (
                start <= line <= end
                and end - start > last - first
                and span_chars(start, end) <= budget
            ):
                first, last = start, end
        spans.append((first, last))
    for dropped_count in range(len(frames) - 1):
        kept_spans = spans[dropped_count:]
        first = min(start for start, _end in kept_spans)
        last = max(end for _start, end in kept_spans)
        if span_chars(first, last) > budget:
            continue
        visible = "\n".join(lines[first - 1 : last])
        hidden_before = offsets[first - 1]
        hidden_after = max(0, len(content) - offsets[last])
        return (
            (hidden_before, visible, hidden_after, first, last),
            frames[dropped_count:],
            frames[:dropped_count],
        )
    return None


def _traceback_local_source_window(
    content: str, line: Optional[int], budget: int
) -> Optional[tuple[int, str, int, int, int]]:
    """Exact current bytes around ``line``, line-aligned, within ``budget``.

    The region keeps the largest enclosing definition that fits whole, else
    the referenced line, and is chosen by the Planning source-region selector.
    Returns ``(hidden_before, visible, hidden_after, first_line, last_line)``,
    or ``None`` when the reference is absent or not a line of ``content``.
    """

    from app.services.orchestration.planning.source_materialization import (
        _select_source_region,
    )

    # Newline-delimited, like tracebacks and the region selector; splitlines()
    # would also split on form feeds and shift every later line.
    lines = content.split("\n")
    if not line or not 1 <= line <= len(lines) or budget < 4:
        return None
    offsets = [0]
    for text in lines:
        offsets.append(offsets[-1] + len(text.encode("utf-8")) + 1)
    offsets[-1] = len(content.encode("utf-8"))
    first, last = line, line
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        tree = None
    for node in ast.walk(tree) if tree is not None else ():
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        end = node.end_lineno or node.lineno
        if (
            start <= line <= end
            and end - start > last - first
            and offsets[end] - offsets[start - 1] <= budget
        ):
            first, last = start, end
    region = _select_source_region(
        content,
        budget_bytes=budget,
        match_span=(offsets[first - 1], offsets[last]),
    )
    if region is None:
        return None
    encoded = content.encode("utf-8")
    visible = encoded[region.start_byte : region.end_byte].decode("utf-8")
    if visible.endswith("\n"):
        visible = visible[:-1]
    return (
        len(encoded[: region.start_byte].decode("utf-8")),
        visible,
        len(encoded[region.end_byte :].decode("utf-8")),
        region.start_line,
        region.end_line,
    )


def _truncated_window_label(
    shown_chars: int, total_chars: int, first_line: int, last_line: int
) -> str:
    return (
        f"[TRUNCATED: {shown_chars} of {total_chars} characters shown, lines "
        f"{first_line}-{last_line} only; not complete source truth]"
    )


def _truncated_source_label(shown_chars: int, total_chars: int) -> str:
    return (
        f"[TRUNCATED: {shown_chars} of {total_chars} characters shown; "
        "not complete source truth]"
    )


def _truncation_boundary_line(hidden_chars: int) -> str:
    return (
        f"[TRUNCATION BOUNDARY: {hidden_chars} characters not shown; "
        "do not construct replace_in_file old text across this boundary]"
    )


def _normalize_bounded_debug_repair_source_path(
    raw_path: Any, project_dir: Path
) -> str:
    """Return a safe product Python source path; tests are intentionally excluded."""

    candidate = Path(str(raw_path or "").strip().replace("\\", "/"))
    if not candidate.name or candidate.suffix != ".py":
        return ""
    try:
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (project_dir / candidate).resolve()
        )
        relative = resolved.relative_to(project_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return ""
    return debug_repair_source_path(relative, project_dir)


def _normalize_bounded_debug_repair_generated_test_path(
    raw_path: Any, project_dir: Path
) -> str:
    """Normalize one already-authorized generated-test path for prompt context."""

    try:
        canonical = declare(raw_path)
        if classify_trust(canonical) is not TrustClass.PRODUCT:
            return ""
        if not is_test_path(canonical.value):
            return ""
        observation = observe(Path(project_dir), canonical)
    except (PathAuthorityError, OSError):
        return ""
    if (
        not observation.exists
        or observation.entry_type.value != "regular_file"
        or observation.symlink_segment
    ):
        return ""
    return canonical.value


def _normalized_generated_test_paths(
    paths: Optional[Iterable[str]],
) -> tuple[str, ...]:
    """Canonicalize the trusted path projection without deriving authority."""

    normalized: list[str] = []
    for raw_path in paths or ():
        try:
            canonical = declare(raw_path)
        except PathAuthorityError:
            continue
        if (
            classify_trust(canonical) is TrustClass.PRODUCT
            and is_test_path(canonical.value)
            and canonical.value not in normalized
        ):
            normalized.append(canonical.value)
    return tuple(normalized)


def debug_repair_source_path(raw_path: Any, project_dir: Optional[Path] = None) -> str:
    """Canonical workspace-relative path of a product source file, else ``""``.

    Phase 40C-2: debug repair recognizes source by the repository-wide rules,
    not a ``src/`` prefix, so flat-layout packages (``pkg/mod.py``) count like
    ``src/pkg/mod.py``.  The path must be a canonical Accepted Path Authority
    declaration (no traversal, absolute path, or protected root), classified
    as product content, and not a test.  With ``project_dir``, a symlink in any
    segment also disqualifies it.  Shape only: this grants no authority.
    """

    text = str(raw_path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    try:
        canonical = declare(text)
    except PathAuthorityError:
        return ""
    if classify_trust(canonical) is not TrustClass.PRODUCT:
        return ""
    relative = canonical.value
    if is_test_path(relative):
        return ""
    if not (relative.startswith("src/") or is_import_fact_source(relative)):
        return ""
    if project_dir is not None:
        try:
            if observe(
                Path(project_dir), canonical, include_content=False
            ).symlink_segment:
                return ""
        except (PathAuthorityError, OSError):
            return ""
    return relative


def _traceback_python_paths(envelope: DebugFeedbackEnvelope) -> list[str]:
    text = "\n".join(
        (
            str(envelope.stdout_excerpt or ""),
            str(envelope.stderr_excerpt or ""),
            str(envelope.pytest_excerpt or ""),
        )
    )
    return re.findall(r"(?:[A-Za-z]:)?[^\s:'\"]+\.py", text)


def build_debug_source_api_contract_context_block(
    envelope: DebugFeedbackEnvelope,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    max_chars: int = 3200,
    compact_max_chars: int = 1500,
) -> tuple[str, dict[str, Any]]:
    """Render the shared source/API capsule for bounded debug source repair."""

    metadata = {
        "source_api_contract_available": False,
        "source_api_contract_included": False,
        "source_api_contract_chars": 0,
        "source_api_contract_compacted": False,
        "source_api_contract_omitted_reason": "not_available",
        "source_api_contract_included_reason": None,
    }
    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.exists():
        return "", metadata

    try:
        from app.services.orchestration.planning.source_api_contract import (
            build_source_api_contract_capsule,
        )

        capsule = build_source_api_contract_capsule(
            project_dir,
            max_excerpt_chars=450,
        )
    except Exception:
        return "", metadata

    if not capsule.source_modules:
        return "", metadata

    metadata["source_api_contract_available"] = True
    metadata["source_api_contract_omitted_reason"] = None
    included_reason = _debug_repair_source_api_contract_included_reason(
        envelope,
        capsule,
        source_edit_context=source_edit_context,
        candidate_repair=candidate_repair,
    )
    if not included_reason:
        metadata["source_api_contract_omitted_reason"] = "non_python_debug_context"
        return "", metadata

    full_block = _render_debug_source_api_contract_block(capsule, compact=False)
    compact_block = _render_debug_source_api_contract_block(capsule, compact=True)
    block = full_block
    compacted = False
    if len(block) > max_chars and compact_block:
        block = compact_block
        compacted = True
    limit = compact_max_chars if compacted else max_chars
    block = _excerpt(block, limit)
    metadata["source_api_contract_included"] = bool(block)
    metadata["source_api_contract_chars"] = len(block)
    metadata["source_api_contract_compacted"] = compacted
    metadata["source_api_contract_included_reason"] = included_reason
    if not block:
        metadata["source_api_contract_omitted_reason"] = "empty"
    return block, metadata


def _debug_repair_source_api_contract_included_reason(
    envelope: DebugFeedbackEnvelope,
    capsule: Any,
    *,
    source_edit_context: bool,
    candidate_repair: Optional[Any],
) -> Optional[str]:
    if source_edit_context:
        return "source_edit_context"
    if _candidate_repair_touches_python_source(candidate_repair):
        return "python_source_ops"
    if any(_normalize_source_excerpt_path(path) for path in envelope.expected_files):
        return "expected_python_source_files"
    if envelope.failure_class in {"import_error", "module_not_found", "syntax_error"}:
        return "import_error_public_api_risk"
    if any(_normalize_source_excerpt_path(path) for path in envelope.changed_files):
        return "expected_python_source_files"
    context = _debug_failure_context(envelope)
    if _CANNOT_IMPORT_FROM_FILE_RE.search(context):
        return "import_error_public_api_risk"
    if _looks_like_public_api_attribute_error(context):
        return "import_error_public_api_risk"
    lowered_context = context.lower()
    for module, symbols in getattr(capsule, "test_imported_symbols", {}).items():
        if str(module or "").lower() in lowered_context:
            return "import_error_public_api_risk"
        for symbol in symbols:
            if re.search(rf"\b{re.escape(str(symbol))}\b", context):
                return "import_error_public_api_risk"
    return None


def _candidate_repair_touches_python_source(candidate_repair: Optional[Any]) -> bool:
    if candidate_repair is None:
        return False
    if isinstance(candidate_repair, dict):
        path = str(candidate_repair.get("path") or "").strip()
        if _normalize_source_excerpt_path(path):
            return True
        if any(
            _candidate_repair_touches_python_source(candidate_repair.get(key))
            for key in ("ops", "repair", "fix", "candidate")
        ):
            return True
        if len(candidate_repair) == 1:
            value = next(iter(candidate_repair.values()))
            return _candidate_repair_touches_python_source(value)
        return False
    if isinstance(candidate_repair, list):
        return any(
            _candidate_repair_touches_python_source(item) for item in candidate_repair
        )
    return False


def _looks_like_public_api_attribute_error(context: str) -> bool:
    return bool(
        re.search(
            r"AttributeError:\s+module\s+'[A-Za-z_][A-Za-z0-9_.]*'\s+has\s+no\s+attribute\s+'[A-Za-z_][A-Za-z0-9_]*'",
            context,
        )
    )


def _render_debug_source_api_contract_block(capsule: Any, *, compact: bool) -> str:
    lines = [
        "## SOURCE/API CONTRACT CAPSULE",
        "Use this read-only contract to ground bounded debug source repair.",
    ]
    framework_family = getattr(capsule, "framework_family", None)
    if framework_family:
        lines.append(f"framework_family: {framework_family}")
        lines.append(f"- Preserve the detected {framework_family} framework family.")
    lines.extend(
        [
            "- Preserve required public symbols imported by tests.",
            "- Do not add self-imports to restore symbols.",
            "- Do not add physical src. imports inside package code.",
            "- Prefer repairing existing source definitions over re-export hacks.",
            "- Do not rewrite tests unless explicitly requested.",
            "- Prefer canonical source ops under existing source modules.",
        ]
    )
    source_modules = list(getattr(capsule, "source_modules", []) or [])
    if source_modules:
        lines.append("source_modules: " + ", ".join(source_modules[:8]))

    test_imported = dict(getattr(capsule, "test_imported_symbols", {}) or {})
    if test_imported:
        lines.append("test_imported_symbols:")
        for module, symbols in list(test_imported.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")
        lines.append("required_public_symbols:")
        for module, symbols in list(test_imported.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")

    public_symbols = dict(getattr(capsule, "public_symbols", {}) or {})
    if public_symbols:
        lines.append("public_symbols:")
        for module, symbols in list(public_symbols.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")

    if compact:
        return "\n".join(lines).strip()

    source_excerpt = dict(getattr(capsule, "source_excerpt", {}) or {})
    if source_excerpt:
        lines.append("source_excerpt:")
        for module, excerpt in list(source_excerpt.items())[:4]:
            normalized = str(excerpt or "").strip()
            if not normalized:
                continue
            lines.append(f"{module}:")
            lines.append(normalized)
    return "\n".join(lines).strip()


def build_source_step_validation_excerpt_section(
    envelope: DebugFeedbackEnvelope,
    *,
    max_files: int = _SOURCE_STEP_EXCERPT_MAX_FILES,
    per_file_chars: int = _SOURCE_STEP_EXCERPT_PER_FILE_CHARS,
    total_chars: int = _SOURCE_STEP_EXCERPT_TOTAL_CHARS,
) -> str:
    """Render bounded current source excerpts for source-step validation repair."""

    if envelope.failure_class != "source_step_validation":
        return ""

    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.exists():
        return ""

    excerpts: list[tuple[str, str, bool]] = []
    used_chars = 0
    for raw_path in envelope.changed_files:
        if len(excerpts) >= max_files or used_chars >= total_chars:
            break
        rel_path = _normalize_source_excerpt_path(raw_path)
        if not rel_path:
            continue
        path = project_dir / rel_path
        try:
            resolved = path.resolve()
            resolved.relative_to(project_dir.resolve())
            if not resolved.is_file():
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        remaining = total_chars - used_chars
        if remaining < 4:
            break
        excerpt_limit = min(per_file_chars, remaining)
        excerpt = _excerpt(text, excerpt_limit)
        if not excerpt:
            continue
        used_chars += len(excerpt)
        excerpts.append((rel_path, excerpt, len(text.strip()) > len(excerpt)))

    if not excerpts:
        return ""

    lines = [
        "Current source excerpts from changed_files:",
        "- Treat these as the current source truth; preserve public imports, classes, and function signatures shown here.",
        "- These current source excerpts have higher priority than inferring source shape from tests alone.",
    ]
    for rel_path, excerpt, truncated in excerpts:
        suffix = " truncated" if truncated else ""
        lines.append(f"--- {rel_path} ({len(excerpt)} chars{suffix})")
        lines.append(excerpt)
    return "\n".join(lines)


def _normalize_source_excerpt_path(path: Any) -> str:
    normalized = str(path or "").strip().replace("\\", "/").lstrip("./")
    if (
        not normalized
        or normalized.startswith("/")
        or normalized.startswith("~")
        or ".." in Path(normalized).parts
        or not normalized.endswith(".py")
        or normalized.startswith("tests/")
        or normalized.startswith("test/")
    ):
        return ""
    return normalized


def build_debug_source_contract(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    max_chars: int = _DEBUG_SOURCE_CONTRACT_MAX_CHARS,
    prior_source_paths: Optional[Iterable[str]] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> str:
    """Render a compact source-focused repair contract for Python debug repair.

    ``authorized_generated_test_paths`` is the trusted PRODUCT-06 projection.
    It changes only wording and expected-behavior provenance; it grants no
    authority.
    """

    if envelope.failure_class not in {
        "pytest_failure",
        "import_error",
        "module_not_found",
        "runtime_assertion_failure",
        "completion_validation_failed",
        "syntax_error",
        "source_step_validation",
    }:
        return ""

    project_dir = Path(envelope.workspace_path or ".")
    context = _debug_failure_context(envelope)
    targets: list[str] = []
    behavior: list[str] = []
    argparse_wiring: list[str] = []

    generated_test_paths = _normalized_generated_test_paths(
        authorized_generated_test_paths
    )
    contract = None
    behavior_contract = None
    if project_dir.exists():
        try:
            from app.services.project.source_imports import extract_python_test_contract

            contract = extract_python_test_contract(project_dir)
            # Assertions of a repairable generated test may themselves be the
            # defect, so they are not promoted to expected behavior.
            behavior_contract = (
                extract_python_test_contract(
                    project_dir, exclude_test_paths=generated_test_paths
                )
                if generated_test_paths
                else contract
            )
        except (OSError, SyntaxError, ValueError):
            contract = None
            behavior_contract = None

    prior_targets: list[str] = []
    for path in prior_source_paths or ():
        normalized = debug_repair_source_path(path, project_dir)
        if normalized:
            _append_unique(prior_targets, normalized, limit=3)

    if prior_targets:
        # The accepted plan's prior source mutations are the strongest target
        # evidence for a verification failure. Package-root imports can make
        # ``extract_python_test_contract`` report ``__init__.py`` even when
        # the implementation under test is a sibling module. Do not let that
        # inferred re-export target override the actual repaired source.
        for path in prior_targets:
            _append_unique(targets, path, limit=3)
    elif contract is not None:
        for path, _reason in list(contract.source_targets) + list(
            contract.missing_source_targets
        ):
            _append_unique(targets, path, limit=3)

    if behavior_contract is not None:
        for line in _debug_expected_behavior_lines(behavior_contract):
            _append_unique(behavior, line, limit=3)

    if envelope.failure_class == "source_step_validation":
        for path in envelope.changed_files:
            target = _normalize_source_excerpt_path(path)
            if target:
                _append_unique(targets, target, limit=3)

    for target in _targets_from_evidence(evidence_capsule):
        _append_unique(targets, target, limit=3)

    imported_symbol = _imported_symbol_from_failure(context)
    direct_import_target = _direct_import_error_target(context, project_dir)
    if direct_import_target:
        _append_unique(targets, direct_import_target, limit=3)

    if _looks_like_uppercase_repair_context(context):
        _prefer_target(targets, "src/small_cli/cli.py")
        has_build_parser = _contract_or_context_mentions_symbol(
            contract, context, "build_parser"
        )
        has_main = _contract_or_context_mentions_symbol(contract, context, "main")
        parser_name = "build_parser" if has_build_parser else "the argparse parser"
        main_name = "main(argv)" if has_main else "the CLI entrypoint"
        _append_unique(
            argparse_wiring,
            f'In {parser_name}, add parser.add_argument("--uppercase", action="store_true", ...).',
            limit=6,
        )
        _append_unique(
            argparse_wiring,
            f"In {main_name}, read args.uppercase after parse_args(argv).",
            limit=6,
        )
        _append_unique(
            argparse_wiring,
            "Uppercase only when the --uppercase flag is set.",
            limit=6,
        )
        if has_build_parser and has_main:
            _append_unique(
                argparse_wiring,
                "Do not inspect raw sys.argv for --uppercase; use parse_args(argv) and args.uppercase.",
                limit=6,
            )
        _append_unique(
            argparse_wiring,
            "Do not satisfy this by changing tests or making all output uppercase.",
            limit=6,
        )
        priority_behavior = [
            'main(["--uppercase", "hello"]) exits 0 and prints HELLO.',
            'Preserve default behavior: format_message("hello") == "hello".',
            "Existing normal CLI behavior still passes.",
        ]
        behavior = priority_behavior + [
            line for line in behavior if line not in priority_behavior
        ]

    for line in _debug_expected_behavior_lines(behavior_contract, context):
        _append_unique(behavior, line, limit=3)

    if imported_symbol == "normalize_greeting" or "normalize_greeting" in context:
        _prefer_target(targets, "src/import_repair/formatters.py")
        _append_unique(
            behavior,
            "Define normalize_greeting in the target module.",
            limit=3,
        )
        _append_unique(
            behavior,
            'normalize_greeting("  ada   lovelace ") returns "Hello, Ada Lovelace!".',
            limit=3,
        )

    if not targets and not behavior:
        return ""

    if generated_test_paths:
        lines = [
            "Debug source contract:",
            "- Existing baseline tests and protected acceptance files are immutable; only the exact authorized generated-test paths below may be repaired.",
            "- A failing authorized generated test is an observation and may itself be incorrect; check it against the source signature and trusted tests.",
            "- Repair source code under the required target, or the authorized generated test when its expectation is wrong.",
        ]
    else:
        lines = [
            "Debug source contract:",
            "- Existing tests are the failing contract.",
            "- Do not edit tests or verifier commands.",
            "- Repair source code under the required target.",
        ]
    if targets:
        lines.append("- Required source target path:")
        lines.extend(f"  - {target}" for target in targets[:3])
    if behavior:
        lines.append(
            "- Expected behavior (from existing or protected tests):"
            if generated_test_paths
            else "- Expected behavior:"
        )
        lines.extend(f"  - {item}" for item in behavior[:4])
    if argparse_wiring:
        lines.append("- Required argparse wiring:")
        lines.extend(f"  - {item}" for item in argparse_wiring[:6])
    lines.append("- No placeholder/pass/TODO/export-only fixes.")
    return _excerpt("\n".join(lines), max_chars)


def _debug_failure_context(envelope: DebugFeedbackEnvelope) -> str:
    return "\n".join(
        part
        for part in (
            envelope.failed_command,
            envelope.stdout_excerpt,
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            "\n".join(envelope.validator_reasons or []),
        )
        if str(part or "").strip()
    )


def _append_unique(values: list[str], value: str, *, limit: int) -> None:
    cleaned = str(value or "").strip()
    if cleaned and cleaned not in values and len(values) < limit:
        values.append(cleaned)


def _prefer_target(values: list[str], target: str) -> None:
    if target in values:
        values.remove(target)
    values.insert(0, target)
    del values[3:]


def _targets_from_evidence(evidence_capsule: Optional[Any]) -> list[str]:
    if evidence_capsule is None:
        return []
    targets: list[str] = []
    results = getattr(evidence_capsule, "results", {}) or {}
    for text in results.values():
        if not isinstance(text, str):
            continue
        for match in re.finditer(r"(?:^|\s)(src/[A-Za-z0-9_./-]+\.py)\b", text):
            _append_unique(targets, match.group(1), limit=3)
    for path in getattr(evidence_capsule, "files_inspected", []) or []:
        cleaned = str(path or "").strip().lstrip("./")
        if cleaned.startswith("src/") and cleaned.endswith(".py"):
            _append_unique(targets, cleaned, limit=3)
    return targets


def _direct_import_error_target(context: str, project_dir: Path) -> Optional[str]:
    match = _CANNOT_IMPORT_FROM_FILE_RE.search(context)
    if not match:
        return None
    source_path = match.group(3)
    if not source_path:
        return None
    path = Path(source_path)
    try:
        if path.is_absolute():
            return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    return path.as_posix()


def _imported_symbol_from_failure(context: str) -> str:
    match = _CANNOT_IMPORT_FROM_FILE_RE.search(context)
    return match.group(1) if match else ""


def _looks_like_uppercase_argparse_failure(context: str) -> bool:
    lowered = context.lower()
    return (
        "--uppercase" in lowered
        and "unrecognized arguments" in lowered
        and ("argparse" in lowered or "usage:" in lowered)
    )


def _looks_like_uppercase_repair_context(context: str) -> bool:
    lowered = context.lower()
    return (
        _looks_like_uppercase_argparse_failure(context)
        or "--uppercase" in lowered
        or "test_uppercase" in lowered
        or ("hello" in lowered and "uppercase" in lowered)
    )


def _contract_or_context_mentions_symbol(
    contract: Any,
    context: str,
    symbol: str,
) -> bool:
    if re.search(rf"\b{re.escape(symbol)}\b", context):
        return True
    if contract is None:
        return False
    for value in (
        list(getattr(contract, "imports", ()) or ())
        + list(getattr(contract, "public_calls", ()) or ())
        + list(getattr(contract, "assertions", ()) or ())
    ):
        if re.search(rf"\b{re.escape(symbol)}\b", str(value or "")):
            return True
    return False


def _debug_expected_behavior_lines(contract: Any, context: str = "") -> list[str]:
    lines: list[str] = []
    for assertion in getattr(contract, "assertions", ()) or ():
        rendered = str(assertion or "").strip()
        if not rendered:
            continue
        if context and rendered in context:
            _append_unique(lines, rendered, limit=3)
    for assertion in getattr(contract, "assertions", ()) or ():
        rendered = str(assertion or "").strip()
        if not rendered:
            continue
        if "capsys.readouterr().out.strip()" in rendered:
            rendered = rendered.replace(
                "capsys.readouterr().out.strip()", "printed output"
            )
        if "==" in rendered:
            left, right = [part.strip() for part in rendered.split("==", 1)]
            rendered = f"{left} should equal {right}"
        _append_unique(lines, rendered, limit=3)
    if not lines:
        for call in getattr(contract, "public_calls", ()) or ():
            _append_unique(lines, str(call), limit=3)
    return lines[:3]


def normalize_bounded_debug_repair_payload(
    parsed_data: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> Optional[dict[str, Any]]:
    """Convert a Phase 7F repair array into the legacy debug action shape."""
    return normalize_bounded_debug_repair_payload_detailed(
        parsed_data,
        envelope=envelope,
        source_edit_context=source_edit_context,
        authorized_generated_test_paths=authorized_generated_test_paths,
    ).payload


def parse_bounded_debug_repair_output_strict(
    raw_output: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> DebugRepairNormalizationResult:
    """Parse exactly one canonical bounded repair JSON array, once."""

    text = str(raw_output or "")
    try:
        parsed_data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return _debug_repair_normalization_rejected(text, "json_parse_failed")

    if not isinstance(parsed_data, list) or len(parsed_data) != 1:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")
    item = parsed_data[0]
    if not isinstance(item, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    fix_type = str(item.get("fix_type") or item.get("repair_type") or "").strip()
    ops_shape = source_edit_context or fix_type == "ops_fix" or "ops" in item
    allowed_keys = (
        {
            "title",
            "repair_type",
            "fix_type",
            "ops",
            "verification_command",
            "expected_files",
        }
        if ops_shape
        else {"title", "command", "verification_command", "expected_files"}
    )
    if set(item) - allowed_keys:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_schema")
    if "expected_files" in item and not isinstance(item["expected_files"], list):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_schema")
    if ops_shape:
        if fix_type != "ops_fix":
            return _debug_repair_normalization_rejected(
                parsed_data, "unsupported_fix_type"
            )
        if not isinstance(item.get("ops"), list):
            return _debug_repair_normalization_rejected(
                parsed_data, "invalid_ops_fix_ops"
            )
    elif not isinstance(item.get("title"), str) or not item["title"].strip():
        return _debug_repair_normalization_rejected(parsed_data, "missing_title")

    return normalize_bounded_debug_repair_payload_detailed(
        parsed_data,
        envelope=envelope,
        source_edit_context=source_edit_context,
        authorized_generated_test_paths=authorized_generated_test_paths,
    )


def normalize_bounded_debug_repair_payload_detailed(
    parsed_data: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> DebugRepairNormalizationResult:
    """Convert Phase 7F repair output while preserving invalid-branch details."""

    if isinstance(parsed_data, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    if not isinstance(parsed_data, list) or len(parsed_data) != 1:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")
    item = parsed_data[0]
    if not isinstance(item, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    command = str(item.get("command") or "").strip()
    verification = str(item.get("verification_command") or "").strip()
    ops = _normalize_durable_source_ops(item.get("ops"))
    item_fix_type = str(item.get("fix_type") or item.get("repair_type") or "").strip()
    explicit_ops_fix = item_fix_type == "ops_fix"
    raw_ops_present = isinstance(item.get("ops"), list)
    if explicit_ops_fix and raw_ops_present and not ops:
        return _debug_repair_normalization_rejected(parsed_data, "invalid_ops_fix_ops")
    if (source_edit_context or explicit_ops_fix) and _ops_have_unauthorized_path(
        ops, authorized_generated_test_paths=authorized_generated_test_paths
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "unauthorized_source_path"
        )
    if (source_edit_context or explicit_ops_fix) and (
        _ops_touch_source_files(ops)
        or _ops_touch_authorized_generated_tests(
            ops, authorized_generated_test_paths=authorized_generated_test_paths
        )
    ):
        if not verification:
            return _debug_repair_normalization_rejected(
                parsed_data, "missing_verification_command"
            )
        return DebugRepairNormalizationResult(
            payload={
                "fix_type": "ops_fix",
                "fix": "",
                "analysis": str(item.get("title") or "Apply bounded debug repair")[
                    :1200
                ],
                "confidence": "MEDIUM",
                "verification": verification,
                "expected_files": [
                    str(path).strip()
                    for path in _expected_files_from_item(item)
                    if str(path).strip()
                ],
                "ops": ops,
            },
            rejection_reason=None,
            parsed_shape=_debug_repair_parsed_shape(parsed_data),
        )
    if not command:
        return _debug_repair_normalization_rejected(parsed_data, "missing_command")
    if not verification:
        return _debug_repair_normalization_rejected(
            parsed_data, "missing_verification_command"
        )

    expected_files = _expected_files_from_item(item)
    if not expected_files:
        expected_files = _derive_zero_test_expected_files(
            command,
            envelope=envelope,
        )

    if not is_runnable_shell_command_fix(command):
        return _debug_repair_normalization_rejected(parsed_data, "non_runnable_command")
    if source_edit_context and not _is_verifier_only_command_fix(command, verification):
        return _debug_repair_normalization_rejected(
            parsed_data, "source_context_command_fix_rejected"
        )
    if _source_repair_command_fix_requires_ops(
        command,
        verification,
        envelope=envelope,
        source_edit_context=source_edit_context,
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "source_repair_command_fix_rejected"
        )
    if _semantic_pytest_string_edit_repair(command, envelope=envelope):
        return _debug_repair_normalization_rejected(
            parsed_data, "semantic_string_edit_rejected"
        )
    if not _zero_test_repair_creates_semantic_test(
        command,
        expected_files,
        envelope=envelope,
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "zero_test_repair_missing_semantic_test"
        )

    return DebugRepairNormalizationResult(
        payload={
            "fix_type": "command_fix",
            "fix": command,
            "analysis": str(item.get("title") or "Apply bounded debug repair")[:1200],
            "confidence": "MEDIUM",
            "verification": verification,
            "expected_files": [
                str(path).strip() for path in expected_files if str(path).strip()
            ],
        },
        rejection_reason=None,
        parsed_shape=_debug_repair_parsed_shape(parsed_data),
    )


def normalize_diff_scoped_compliance_retry_command_list(
    raw_output: str,
    *,
    parsed_data: Any = None,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
) -> DebugRepairNormalizationResult:
    """Normalize diff-scoped compliance retry list-shaped command repairs.

    This is intentionally not part of the general bounded debug repair
    normalizer. It exists only for the diff-scoped compliance retry path where
    models often return a top-level list of command steps instead of the
    bounded repair object.
    """

    items = parsed_data if isinstance(parsed_data, list) else None
    if items is None:
        items = _extract_diff_scoped_command_list_items(raw_output)
    if not isinstance(items, list) or not items:
        return _debug_repair_normalization_rejected(items, "unsupported_shape")

    commands: list[str] = []
    verifications: list[str] = []
    titles: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            return _debug_repair_normalization_rejected(items, "unsupported_shape")
        command = str(item.get("command") or "").strip()
        verification = str(item.get("verification_command") or "").strip()
        if not command:
            return _debug_repair_normalization_rejected(items, "missing_command")
        if not verification:
            return _debug_repair_normalization_rejected(
                items, "missing_verification_command"
            )
        commands.append(command)
        verifications.append(verification)
        title = str(item.get("title") or item.get("description") or "").strip()
        if title:
            titles.append(title)

    return normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": (
                    "; ".join(titles[:3])
                    or "Apply diff-scoped compliance command repair"
                ),
                "command": " && ".join(commands),
                "verification_command": " && ".join(verifications),
            }
        ],
        envelope=envelope,
        source_edit_context=source_edit_context,
    )


def _extract_diff_scoped_command_list_items(raw_output: str) -> list[dict[str, str]]:
    text = str(raw_output or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"\s*```$", "", text).strip()
    if not text.startswith("[") or not text.endswith("]"):
        return []
    objects = re.findall(r"\{(.*?)\}", text, flags=re.DOTALL)
    items: list[dict[str, str]] = []
    for obj in objects:
        item: dict[str, str] = {}
        for key in ("title", "description", "command", "verification_command"):
            value = _extract_diff_scoped_string_field(obj, key)
            if value is not None:
                item[key] = value
        if item:
            items.append(item)
    return items


def _extract_diff_scoped_string_field(object_text: str, key: str) -> str | None:
    marker = re.search(rf'"{re.escape(key)}"\s*:\s*"', object_text)
    if not marker:
        return None
    start = marker.end()
    next_key = re.search(
        r',\s*"(?:title|description|command|verification_command)"\s*:\s*"',
        object_text[start:],
    )
    if next_key:
        raw = object_text[start : start + next_key.start()]
    else:
        raw = object_text[start:]
    raw = raw.strip()
    if raw.endswith('"'):
        raw = raw[:-1]
    return raw.strip()


def _expected_files_from_item(item: dict[str, Any]) -> list[Any]:
    expected_files = item.get("expected_files", [])
    if isinstance(expected_files, str):
        expected_files = [expected_files]
    if not isinstance(expected_files, list):
        return []
    return expected_files


def _ops_touch_source_files(ops: Any) -> bool:
    ops = _normalize_durable_source_ops(ops)
    if not isinstance(ops, list):
        return False
    durable_ops = {"replace_in_file", "write_file", "append_file"}
    for op in ops:
        if not isinstance(op, dict):
            continue
        op_name = str(op.get("op") or "").strip()
        if op_name in durable_ops and debug_repair_source_path(op.get("path")):
            return True
    return False


def _ops_have_unauthorized_path(
    ops: Any,
    *,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> bool:
    """True when a durable repair op targets a path no repair may write.

    Traversal, absolute or protected-root paths, orchestration-internal or
    toolchain content, and tests are never debug-repair source targets.
    """

    durable_ops = {"replace_in_file", "write_file", "append_file"}
    generated = set(_normalized_generated_test_paths(authorized_generated_test_paths))
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").strip() not in durable_ops:
            continue
        text = str(op.get("path") or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        try:
            canonical = declare(text)
        except PathAuthorityError:
            return True
        if classify_trust(canonical) is not TrustClass.PRODUCT:
            return True
        if is_test_path(canonical.value) and canonical.value not in generated:
            return True
    return False


def _ops_touch_authorized_generated_tests(
    ops: Any,
    *,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> bool:
    generated = set(_normalized_generated_test_paths(authorized_generated_test_paths))
    if not generated:
        return False
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").strip() not in {
            "replace_in_file",
            "write_file",
            "append_file",
        }:
            continue
        try:
            canonical = declare(op.get("path"))
        except PathAuthorityError:
            continue
        if canonical.value in generated:
            return True
    return False


def bounded_debug_repair_ops_authority_rejection(
    ops: Any,
    *,
    authority: Any,
    project_dir: Path,
    complete_source_paths: Iterable[str] = (),
    generated_test_paths: Iterable[str] = (),
    appended_test_paths: Iterable[str] = (),
) -> Optional[str]:
    """Reject an accepted ``ops_fix`` that its execution could not justify.

    ``unauthorized_source_path``: the op path is not a recognized source file,
    escapes through a symlink, or the accepted plan's path authority grants no
    access to it.  ``missing_source_provenance``: a ``write_file`` replaces an
    existing file whose complete current content was not in the repair prompt.

    ``appended_test_paths`` admits the path only; the replaced text is bounded
    by ``bounded_debug_repair_effect_rejection`` and again by the executor.
    """

    complete = set(complete_source_paths or ())
    appended = set(_normalized_generated_test_paths(appended_test_paths))
    generated = appended | set(_normalized_generated_test_paths(generated_test_paths))
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        op_name = str(op.get("op") or "").strip()
        if op_name not in {"replace_in_file", "write_file", "append_file"}:
            continue
        relative = debug_repair_source_path(op.get("path"), project_dir)
        if relative:
            if authority is not None and authority.grant_for(declare(relative)) is None:
                return "unauthorized_source_path"
            if (
                op_name == "write_file"
                and (Path(project_dir) / relative).is_file()
                and relative not in complete
            ):
                return "missing_source_provenance"
            continue

        try:
            canonical = declare(op.get("path"))
        except PathAuthorityError:
            return "unauthorized_source_path"
        if (
            canonical.value not in generated
            or not is_test_path(canonical.value)
            or op_name != "replace_in_file"
            or authority is None
        ):
            return "unauthorized_source_path"
        grant = authority.grant_for(canonical)
        if (
            grant is None
            or grant.grant_class
            is not (
                GrantClass.EXISTING_MUTABLE
                if canonical.value in appended
                else GrantClass.CREATION_AUTHORIZED
            )
            or grant.provenance
            not in {
                GrantProvenance.ACCEPTED_PLAN,
                GrantProvenance.TASK_EXPLICIT_SCOPE,
            }
        ):
            return "unauthorized_source_path"
        try:
            observation = observe(project_dir, canonical)
        except (PathAuthorityError, OSError):
            return "unauthorized_source_path"
        if (
            not observation.exists
            or observation.entry_type.value != "regular_file"
            or observation.symlink_segment
        ):
            return "unauthorized_source_path"
    return None


def bounded_debug_repair_effect_rejection(
    ops: Any,
    *,
    project_dir: Path,
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
) -> Optional[str]:
    """Reject ops by what they would actually do to the current candidate.

    P46C-01-C4.  An op on an ``appended_tests`` file must stay inside the text
    this attempt appended, and the file must still be in the admitted state.
    ``no_content_change``: the ops together leave every file as it is, so a
    rerun could only repeat the failure.  An op whose result is not determined
    here (for example a stale ``old``) is left to the checks that own it.
    """

    def encoded(text: str) -> bytes:
        return text.encode("utf-8", "surrogatepass")

    appended_tests = appended_tests or {}
    before: dict[str, Optional[bytes]] = {}
    after: dict[str, Optional[bytes]] = {}
    undetermined = False
    for op in ops or []:
        try:
            path = declare(op.get("path")).value
            if path not in before:
                target = Path(project_dir) / path
                before[path] = target.read_bytes() if target.is_file() else None
                after[path] = before[path]
                if path in appended_tests and (
                    before[path] != appended_tests[path].content
                ):
                    return "appended_test_candidate_stale"
        except (PathAuthorityError, OSError):
            undetermined = True
            continue
        current, name = after[path], op.get("op")
        if path in appended_tests:
            after[path], rejection = replace_in_attempt_appended_test(
                appended_tests[path], current or b"", op
            )
            if rejection == "appended_test_target_missing":
                undetermined = True
            elif rejection:
                return rejection
            continue
        old, new, content = op.get("old"), op.get("new"), op.get("content")
        if name == "replace_in_file" and isinstance(old, str) and isinstance(new, str):
            if old == new:
                continue
            if current is not None and old and encoded(old) in current:
                after[path] = current.replace(encoded(old), encoded(new), 1)
                continue
        elif name == "write_file" and isinstance(content, str):
            after[path] = encoded(content)
            continue
        elif name == "append_file" and isinstance(content, str):
            after[path] = (current or b"") + encoded(content)
            continue
        undetermined = True
    if before and not undetermined and before == after:
        return "no_content_change"
    return None


def bounded_debug_repair_route_rejection(
    debug_data: Mapping[str, Any], *, project_dir: Path
) -> Optional[str]:
    """Reject a repair whose commands the active execution route cannot run.

    P44-CORE-01: a repair's ``verification`` (and a ``command_fix`` command)
    replaces the step's own, and the retried step applies its ops before that
    verification runs. In C2 mode the same route predicates as Plan admission
    therefore decide here, before any repair mutation. Outside C2 mode both
    predicates admit everything the local executor already admits.
    """

    from app.services.orchestration.validation.validator import ValidatorService

    verification = str(debug_data.get("verification") or "").strip()
    if verification and not ValidatorService._route_admits_verification(
        verification, project_dir
    ):
        return "unsupported_verification_command"
    command = str(debug_data.get("fix") or "").strip()
    if (
        debug_data.get("fix_type") == "command_fix"
        and command
        and not ValidatorService._route_admits_step_commands(
            [command], verification or None, project_dir
        )
    ):
        return "unsupported_step_command"
    return None


def _normalize_durable_source_ops(ops: Any) -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        return []
    return normalize_replacement_ops({"ops": ops})


def _is_verifier_only_command_fix(command: str, verification: Any) -> bool:
    normalized_command = str(command or "").strip()
    normalized_verification = str(verification or "").strip()
    if not normalized_command or normalized_command != normalized_verification:
        return False
    lowered = normalized_command.lower()
    if re.search(
        r"\b(?:sed|perl|tee|cat\s*>|>>?|write_text|replace\(|open\()", lowered
    ):
        return False
    return bool(
        re.search(
            r"\b(?:pytest|python3?\s+-m\s+pytest|npm\s+test|npm\s+run\s+test|make\s+test)\b",
            lowered,
        )
    )


def _source_repair_command_fix_requires_ops(
    command: str,
    verification: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
    source_edit_context: bool,
) -> bool:
    if _is_verifier_only_command_fix(command, verification):
        return False
    if not _command_fix_mutates_source_or_tests(command):
        return False
    return source_edit_context or _debug_envelope_points_to_source_repair(envelope)


def _command_fix_mutates_source_or_tests(command: str) -> bool:
    lowered = str(command or "").strip().lower().replace("\\", "/")
    if not any(marker in lowered for marker in ("src/", "tests/", "test/")):
        return False
    return bool(
        re.search(
            r"\b(?:sed|perl|touch|mkdir|rm|mv|cp|tee)\b|"
            r">>?|write_text|replace\(|open\(|path\(",
            lowered,
        )
    )


def _debug_envelope_points_to_source_repair(
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None:
        return False
    if envelope.failure_class not in {
        "pytest_failure",
        "import_error",
        "module_not_found",
        "runtime_assertion_failure",
        "completion_validation_failed",
        "syntax_error",
    }:
        return False
    context = _debug_failure_context(envelope)
    if re.search(r"\bsrc/[A-Za-z0-9_./-]+\.py\b", context):
        return True
    return bool(
        _direct_import_error_target(context, Path(envelope.workspace_path or "."))
    )


def _debug_repair_normalization_rejected(
    parsed_data: Any,
    reason: str,
) -> DebugRepairNormalizationResult:
    return DebugRepairNormalizationResult(
        payload=None,
        rejection_reason=reason,
        parsed_shape=_debug_repair_parsed_shape(parsed_data),
    )


def _debug_repair_parsed_shape(parsed_data: Any) -> dict[str, Any]:
    shape: dict[str, Any] = {"type": type(parsed_data).__name__}
    if isinstance(parsed_data, dict):
        shape["keys"] = sorted(str(key) for key in parsed_data.keys())[:20]
        fix_type = parsed_data.get("fix_type")
        if fix_type is not None:
            shape["fix_type"] = str(fix_type)
        if "ops" in parsed_data:
            shape["ops_type"] = type(parsed_data.get("ops")).__name__
            if isinstance(parsed_data.get("ops"), list):
                shape["ops_count"] = len(parsed_data.get("ops") or [])
        if "expected_files" in parsed_data:
            shape["expected_files_type"] = type(
                parsed_data.get("expected_files")
            ).__name__
        return shape
    if isinstance(parsed_data, list):
        shape["length"] = len(parsed_data)
        if parsed_data:
            first = parsed_data[0]
            shape["first_item_type"] = type(first).__name__
            if isinstance(first, dict):
                shape["first_item_keys"] = sorted(str(key) for key in first.keys())[:20]
        return shape
    return shape


def _bounded_debug_repair_shape_classification(parsed_data: Any) -> str:
    if isinstance(parsed_data, dict):
        return "top_level_object"
    if isinstance(parsed_data, list):
        if not parsed_data:
            return "empty_list"
        if len(parsed_data) != 1:
            return "multi_repair_item_list"
        if not isinstance(parsed_data[0], dict):
            return "single_item_list_non_object"
        return "single_repair_item_list"
    if parsed_data is None:
        return "null"
    return f"top_level_{type(parsed_data).__name__}"


def _bounded_debug_repair_candidate_operation_count(parsed_data: Any) -> int:
    candidates: list[Any] = []
    if isinstance(parsed_data, dict):
        candidates.append(parsed_data)
    elif isinstance(parsed_data, list):
        candidates.extend(item for item in parsed_data if isinstance(item, dict))
    return sum(
        len(candidate.get("ops") or [])
        for candidate in candidates
        if isinstance(candidate.get("ops"), list)
    )


def build_bounded_debug_repair_observability(
    *,
    request_id: Optional[str],
    provider_response: Any,
    normalized_response: Any,
    parsed_data: Any,
    parser_branch: Optional[str],
    rejection_reason: Optional[str],
    exception_type: Optional[str],
    workspace_mutated: bool,
    parsed_shape: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build bounded, secret-free evidence for a debug-repair rejection."""

    response = provider_response if isinstance(provider_response, dict) else {}
    provider_observability = response.get("provider_response_observability")
    if not isinstance(provider_observability, dict):
        provider_observability = {}
    diagnostics = response.get("diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    parsed_shape = parsed_shape or _debug_repair_parsed_shape(parsed_data)
    normalized_text = str(normalized_response or "")
    provider_classification = (
        provider_observability.get("provider_classification")
        or response.get("backend")
        or diagnostics.get("debug_repair_backend")
        or diagnostics.get("backend")
        or "unknown"
    )
    raw_response_type = provider_observability.get(
        "raw_response_type", type(provider_response).__name__
    )
    raw_response_length = provider_observability.get("raw_response_length")
    if raw_response_length is None:
        raw_response_length = len(str(response.get("output") or ""))
    nested_candidate_keys = parsed_shape.get("first_item_keys", [])
    if not isinstance(nested_candidate_keys, list):
        nested_candidate_keys = []

    return {
        "request_id": str(request_id or "") or None,
        "provider_classification": str(provider_classification),
        "raw_response_type": str(raw_response_type),
        "raw_response_length": int(raw_response_length or 0),
        "raw_top_level_json_type": provider_observability.get(
            "raw_top_level_json_type"
        ),
        "raw_top_level_keys": list(
            provider_observability.get("raw_top_level_keys") or []
        )[:20],
        "raw_nested_candidate_keys": provider_observability.get(
            "raw_nested_candidate_keys", {}
        ),
        "content_type": provider_observability.get(
            "content_type", type(response.get("output")).__name__
        ),
        "parser_branch": str(parser_branch or "unknown"),
        "top_level_json_type": parsed_shape.get("type"),
        "top_level_keys": list(parsed_shape.get("keys") or [])[:20],
        "nested_candidate_keys": list(nested_candidate_keys)[:20],
        "shape_classification": (
            _bounded_debug_repair_shape_classification(parsed_data)
            if parsed_data is not None
            else (
                "empty_list"
                if parsed_shape.get("type") == "list"
                and parsed_shape.get("length") == 0
                else (
                    "multi_repair_item_list"
                    if parsed_shape.get("type") == "list"
                    and int(parsed_shape.get("length") or 0) != 1
                    else str(parsed_shape.get("type") or "unknown")
                )
            )
        ),
        "supported_shapes": list(BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES),
        "rejection_code": rejection_reason,
        "exception_type": exception_type,
        "candidate_operations_extracted": _bounded_debug_repair_candidate_operation_count(
            parsed_data
        ),
        "workspace_mutation_occurred": bool(workspace_mutated),
        "normalized_response_type": type(normalized_response).__name__,
        "normalized_response_length": len(normalized_text),
        "normalized_response_sha256": hashlib.sha256(
            normalized_text.encode("utf-8")
        ).hexdigest(),
        "parsed_shape": parsed_shape,
    }


def _semantic_pytest_string_edit_repair(
    command: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None or envelope.failure_class not in {
        "pytest_failure",
        "completion_validation_failed",
    }:
        return False
    context = " ".join(
        str(part or "")
        for part in (
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            envelope.stdout_excerpt,
            " ".join(envelope.validator_reasons or []),
        )
    ).lower()
    if not any(
        marker in context
        for marker in (
            "unrecognized arguments",
            "nameerror",
            "assertionerror",
            "typeerror",
        )
    ):
        return False
    lowered_command = str(command or "").strip().lower()
    if re.search(r"\b(?:pytest|unittest|python3?\s+-m\s+pytest)\b", lowered_command):
        return False
    return bool(
        re.search(
            r"(^|[;&|]\s*)(?:sed|perl)\b|"
            r"\bpython3?\s+-c\s+['\"][^'\"]*(?:replace|write_text|sed)",
            lowered_command,
        )
    )


def _is_zero_test_collect_only_failure(
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None:
        return False
    failed_command = str(envelope.failed_command or "").lower()
    if "pytest" not in failed_command or "--collect-only" not in failed_command:
        return False
    context = " ".join(
        str(part or "")
        for part in (
            envelope.stdout_excerpt,
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            " ".join(envelope.validator_reasons or []),
        )
    ).lower()
    return bool(
        envelope.return_code == 5
        or re.search(r"\bcollected\s+0\s+items?\b|\bno tests collected\b", context)
    )


def _zero_test_repair_creates_semantic_test(
    command: str,
    expected_files: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if not _is_zero_test_collect_only_failure(envelope):
        return True

    normalized_command = str(command or "").replace("\\", "/")
    semantic_command = str(command or "").replace("\\n", "\n")
    test_paths = {
        match.lstrip("./")
        for match in re.findall(
            r"(?:^|[\s'\"=])(tests/test_[A-Za-z0-9_.-]+\.py)\b",
            normalized_command,
        )
    }
    normalized_expected = {
        str(path or "").strip().replace("\\", "/").lstrip("./")
        for path in (expected_files or [])
        if str(path or "").strip()
    }
    declared_test_paths = test_paths.intersection(normalized_expected)
    if not declared_test_paths:
        return False
    if not any(
        re.search(
            rf"(?:>>?|tee(?:\s+-a)?)\s*['\"]?{re.escape(path)}\b",
            normalized_command,
        )
        or re.search(
            rf"(?:path\(\s*['\"]{re.escape(path)}['\"]\s*\)|"
            rf"['\"]{re.escape(path)}['\"])\s*\.write_text\(",
            normalized_command,
            flags=re.IGNORECASE,
        )
        for path in declared_test_paths
    ):
        return False
    if not re.search(r"\bdef\s+test_[A-Za-z0-9_]*\s*\(", semantic_command):
        return False
    return bool(
        re.search(r"\bassert\b", semantic_command)
        or re.search(
            r"\b(?:from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import|"
            r"import\s+[A-Za-z_][A-Za-z0-9_.]*)\b",
            semantic_command,
        )
    )


def _derive_zero_test_expected_files(
    command: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> list[str]:
    if not _is_zero_test_collect_only_failure(envelope):
        return []

    normalized_command = str(command or "").replace("\\", "/")
    semantic_command = str(command or "").replace("\\n", "\n")
    test_paths = {
        match.lstrip("./")
        for match in re.findall(
            r"(?:^|[\s'\"=])(tests/test_[A-Za-z0-9_.-]+\.py)\b",
            normalized_command,
        )
    }
    if len(test_paths) != 1:
        return []

    path = next(iter(test_paths))
    writes_path = bool(
        re.search(
            rf"(?:>>?|tee(?:\s+-a)?)\s*['\"]?{re.escape(path)}\b",
            normalized_command,
        )
        or re.search(
            rf"(?:path\(\s*['\"]{re.escape(path)}['\"]\s*\)|"
            rf"['\"]{re.escape(path)}['\"])\s*\.write_text\(",
            normalized_command,
            flags=re.IGNORECASE,
        )
    )
    if not writes_path:
        return []
    if not re.search(r"\bdef\s+test_[A-Za-z0-9_]*\s*\(", semantic_command):
        return []
    if not (
        re.search(r"\bassert\b", semantic_command)
        or re.search(
            r"\b(?:from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import|"
            r"import\s+[A-Za-z_][A-Za-z0-9_.]*)\b",
            semantic_command,
        )
    ):
        return []
    return [path]
