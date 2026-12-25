"""Phase 7G minimal diff repair capsule helpers."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from app.services.orchestration.diagnostics.debug_feedback import (
    DebugFeedbackEnvelope,
    build_debug_source_contract,
    captured_failure_excerpt,
    captured_failures_are_visible,
    first_captured_failure,
    render_appended_test_contract,
    render_test_retirement_rule,
    task_contract_section,
    render_diagnosis_contract,
    render_baseline_comparison,
    render_failure_ownership,
    render_repair_verification_rule,
)
from app.services.orchestration.diagnostics.evidence_capsule import (
    infer_missing_python_module_target,
)
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.path_authority import (
    PathAuthorityError,
    declare,
)
from app.services.workspace.path_display import render_workspace_path_for_prompt

DIFF_LINE_LIMIT = 120
DIFF_REPAIR_FAILURE_CLASSES = frozenset(
    {"pytest_failure", "runtime_assertion_failure", "syntax_error", "import_error"}
)


def _declared_relative_path(raw_path: Any) -> str:
    raw = str(raw_path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    try:
        return declare(strip_current_directory_prefix(raw)).value
    except PathAuthorityError:
        return ""


@dataclass
class DiffCapsule:
    primary_file: str
    diff_text: str
    failure_line: str
    failure_class: str
    changed_file_count: int
    workspace_path: str = ""
    schema_version: int = 1

    @property
    def diff_line_count(self) -> int:
        return len(self.diff_text.splitlines())


def snapshot_file_contents(
    project_dir: Path,
    files: List[str],
    max_bytes_per_file: int = 32_000,
) -> Dict[str, str]:
    """Snapshot existing UTF-8 file contents for declared expected files only."""

    snapshots: Dict[str, str] = {}
    for raw_path in files or []:
        rel_path = _declared_relative_path(raw_path)
        if not rel_path:
            continue
        path = (project_dir / rel_path).resolve()
        try:
            if not path.is_relative_to(project_dir.resolve()):
                continue
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if len(raw) > max_bytes_per_file:
                raw = raw[:max_bytes_per_file]
            snapshots[rel_path] = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return snapshots


def _failure_line(envelope: DebugFeedbackEnvelope) -> str:
    combined = "\n".join(
        part
        for part in [
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            *envelope.validator_reasons,
        ]
        if part
    )
    for line in combined.splitlines():
        stripped = line.strip()
        lowered = stripped.lower()
        if not stripped:
            continue
        if (
            "error" in lowered
            or "assert" in lowered
            or "failed" in lowered
            or re.search(r"(?:line\s+\d+|:\d+:)", stripped)
        ):
            return stripped[:500]
    return combined.splitlines()[0].strip()[:500] if combined.splitlines() else ""


def _select_primary_file(changed_files: List[str], failure_line: str) -> Optional[str]:
    normalized = [
        _declared_relative_path(path)
        for path in changed_files
        if " (deleted)" not in str(path or "")
    ]
    normalized = [path for path in normalized if path]
    if not normalized:
        return None
    lowered_failure = failure_line.lower()
    for path in normalized:
        if (
            path.lower() in lowered_failure
            or Path(path).name.lower() in lowered_failure
        ):
            return path
    return normalized[0]


def _read_post_content(project_dir: Path, rel_path: str) -> Optional[str]:
    path = (project_dir / rel_path).resolve()
    try:
        if not path.is_relative_to(project_dir.resolve()) or not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def build_diff_capsule(
    *,
    pre_checksum: Dict[str, str],
    project_dir: Path,
    changed_files: List[str],
    envelope: DebugFeedbackEnvelope,
) -> Optional[DiffCapsule]:
    """Build a minimal diff capsule from a pre-step content snapshot.

    The ``pre_checksum`` name is retained for the Phase 7G roadmap contract. In
    this implementation the caller passes the local pre-step file-content
    snapshot produced by ``snapshot_file_contents``.
    """

    if envelope.failure_class not in DIFF_REPAIR_FAILURE_CLASSES:
        return None
    if not changed_files:
        return None

    missing_module_target = infer_missing_python_module_target(
        "\n".join(
            part for part in [envelope.stderr_excerpt, envelope.pytest_excerpt] if part
        ),
        project_dir,
    )
    if missing_module_target:
        normalized_changed = {
            normalized
            for path in changed_files
            if (normalized := _declared_relative_path(path))
        }
        if missing_module_target not in normalized_changed:
            return None

    failure_line = _failure_line(envelope)
    primary_file = _select_primary_file(changed_files, failure_line)
    if not primary_file:
        return None

    post_content = _read_post_content(project_dir, primary_file)
    if post_content is None:
        return None

    pre_content = pre_checksum.get(primary_file, "")
    diff_lines = list(
        difflib.unified_diff(
            pre_content.splitlines(),
            post_content.splitlines(),
            fromfile=f"a/{primary_file}",
            tofile=f"b/{primary_file}",
            lineterm="",
        )
    )
    if not diff_lines:
        return None

    capped_diff = "\n".join(diff_lines[:DIFF_LINE_LIMIT])
    return DiffCapsule(
        primary_file=primary_file,
        diff_text=capped_diff,
        failure_line=first_captured_failure(envelope)[:500] or failure_line,
        failure_class=envelope.failure_class,
        changed_file_count=len(changed_files),
        workspace_path=str(project_dir),
    )


def build_bounded_diff_repair_prompt(
    capsule: DiffCapsule,
    evidence_capsule: Optional[Any] = None,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    *,
    source_context: str = "",
    repair_target_paths: Optional[List[str]] = None,
    complete_source_paths: Optional[List[str]] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    appended_tests: Optional[Mapping[str, Any]] = None,
    prior_source_paths: Optional[Iterable[str]] = None,
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
    source_context_metadata: Optional[Mapping[str, Any]] = None,
    step_owns_verification: bool = False,
    retirable_tests: Iterable[str] = (),
    task_description: Optional[str] = None,
) -> str:
    targets = [
        str(path).strip() for path in repair_target_paths or [] if str(path).strip()
    ]
    complete = [
        str(path).strip() for path in complete_source_paths or [] if str(path).strip()
    ]
    generated_tests = [
        str(path).strip()
        for path in authorized_generated_test_paths or ()
        if str(path).strip()
    ]
    workspace = render_workspace_path_for_prompt(Path(capsule.workspace_path or "."))
    evidence_section = ""
    if evidence_capsule is not None:
        from app.services.orchestration.diagnostics.evidence_capsule import (
            render_evidence_section,
        )

        rendered = render_evidence_section(evidence_capsule)
        if rendered:
            evidence_section = f"\n{rendered}\n"
    source_contract = (
        build_debug_source_contract(
            envelope,
            evidence_capsule,
            prior_source_paths=prior_source_paths,
            authorized_generated_test_paths=generated_tests,
        )
        if envelope
        else ""
    )
    source_contract_section = f"\n{source_contract}\n" if source_contract else ""
    target_section = (
        "\n".join(f"- {path}" for path in targets)
        if targets
        else "- (none supplied; do not propose filesystem edits)"
    )
    complete_section = (
        ", ".join(complete)
        if complete
        else "(none; whole-file writes are not grounded)"
    )
    source_context_section = (
        f"\nCurrent source context (bounded):\n{source_context}\n"
        if source_context
        else "\nCurrent source context: (none supplied)\n"
    )
    appended_test_section = render_appended_test_contract(appended_tests)
    created_tests = [
        path for path in generated_tests if path not in (appended_tests or {})
    ]
    generated_test_section = ""
    generated_test_rule = "6. Do not modify tests or rewrite unrelated files.\n"
    if created_tests:
        generated_test_section = (
            "\nAuthorized generated-test paths (conditionally repairable before publication):\n"
            + "".join(f"- {path}\n" for path in created_tests)
            + "Only these exact paths may receive replace_in_file operations, using current visible text. Do not remove, rename or skip tests, and do not remove assertions. Existing baseline tests, protected acceptance files, and all other test paths remain immutable.\n"
        )
        generated_test_rule = "6. Do not modify existing baseline tests, protected acceptance files, or any test path not listed in the authorized generated-test paths section.\n"
    if appended_tests:
        generated_test_rule = "6. Do not modify baseline tests, protected acceptance files, or any test text outside the test repair contracts above.\n"
    ops_fields = "an ops array, and verification_command"
    example_verification = ',"verification_command":"..."'
    if step_owns_verification:
        ops_fields, example_verification = "and an ops array", ""
    diff_text = capsule.diff_text
    failure_section = ""
    captured = captured_failure_excerpt(envelope) if envelope is not None else ""
    if captured:
        # Every captured failure, not only the failure line above the diff.
        failure_section = (
            f"Captured failures:\n{captured}\n"
            + render_failure_ownership(
                envelope,
                created_test_paths=created_tests,
                appended_tests=appended_tests,
                accepted_operations=accepted_operations,
            )
            + render_baseline_comparison(envelope)
        )
        if capsule.primary_file in generated_tests and captured_failures_are_visible(
            envelope, source_context_metadata or {}
        ):
            diff_text = (
                f"(omitted: {capsule.primary_file} was written by this attempt and "
                "its failing tests are shown as current content below)"
            )
    return (
        "Return a bare JSON array of exactly one structured repair object. "
        "Do not return prose, markdown, comments, or fenced code outside the JSON.\n\n"
        f"Workspace scope: {workspace}\n"
        f"Failure class: {capsule.failure_class}\n"
        f"Primary file: {capsule.primary_file}\n"
        f"Failure line: {capsule.failure_line}\n"
        f"{task_contract_section(task_description)[0]}\n"
        "Unified diff capsule:\n"
        f"{diff_text}\n"
        f"{failure_section}"
        f"{evidence_section}\n"
        f"{source_contract_section}"
        "Repair target paths from the accepted plan's executed operations "
        "(each operation is still checked by Path Authority):\n"
        f"{target_section}\n"
        f"Complete current source files shown: {complete_section}\n"
        f"{source_context_section}"
        f"{generated_test_section}"
        f"{appended_test_section}"
        f"{render_test_retirement_rule(retirable_tests)}"
        f"{render_diagnosis_contract(test_repair=bool(generated_tests))}"
        "Rules:\n"
        "1. The parser accepts one object with diagnosis, then repair_type or fix_type "
        f"set to ops_fix, {ops_fields}.\n"
        "2. Use only replace_in_file (exact old and new), write_file (complete content), "
        "or append_file (content) operations.\n"
        "3. Use only a repair target path listed above. The diff capsule and source "
        "context provide evidence; neither grants write authority.\n"
        "4. For replace_in_file, copy old exactly from the visible current source context.\n"
        "5. Use write_file only for paths listed as complete current source files above.\n"
        f"{generated_test_rule}"
        f"7. {render_repair_verification_rule(step_owns_verification)}\n"
        "8. Use relative paths only; no absolute paths, `..`, or `~`.\n"
        "9. Do not include full stdout/stderr, planning context, or session history.\n"
        '10. Output this shape: [{"diagnosis":"...","repair_type":"ops_fix",'
        '"ops":[{"op":"replace_in_file","path":"...","old":"exact current text",'
        f'"new":"replacement"}}]{example_verification}}}].\n'
    )
