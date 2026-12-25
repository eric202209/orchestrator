"""Planning plan-shape helpers."""

from __future__ import annotations

from typing import Any

from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.planning.prompt_contracts import (
    VERIFICATION_SHAPE_RULE,
)


def prune_unmaterialized_expected_files(
    plan: list[dict[str, Any]],
    unmaterialized_paths: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Drop expected_files entries that validation proved are not outputs."""

    if not unmaterialized_paths:
        return plan, {"changed": False, "reason": "no_unmaterialized_expected_files"}

    stale_paths = {
        strip_current_directory_prefix(str(path or "").strip().rstrip("/"))
        for path in unmaterialized_paths
        if str(path or "").strip()
    }
    if not stale_paths:
        return plan, {"changed": False, "reason": "empty_unmaterialized_expected_files"}

    concrete_op_paths = {
        strip_current_directory_prefix(str(op.get("path") or "").strip().rstrip("/"))
        for step in plan
        if isinstance(step, dict)
        for op in (step.get("ops") or [])
        if isinstance(op, dict)
        and str(op.get("op") or "") in {"write_file", "append_file", "replace_in_file"}
        and str(op.get("path") or "").strip()
    }
    if not concrete_op_paths:
        return plan, {"changed": False, "reason": "no_concrete_file_ops"}

    referenced_paths: set[str] = set()
    for step in plan:
        if not isinstance(step, dict):
            continue
        step_text = "\n".join(
            [str(step.get("verification") or "")]
            + [str(command or "") for command in (step.get("commands") or [])]
        )
        normalized_step_text = step_text.replace("\\", "/")
        for path in stale_paths:
            if not path:
                continue
            if path in normalized_step_text:
                referenced_paths.add(path)
                continue
            if path.startswith("tests/") and "tests" in normalized_step_text:
                referenced_paths.add(path)
                continue
            if path == "tests" and "tests" in normalized_step_text:
                referenced_paths.add(path)

    changed = False
    removed: list[str] = []
    normalized: list[dict[str, Any]] = []
    for step in plan:
        if not isinstance(step, dict):
            normalized.append(step)
            continue
        updated = dict(step)
        expected_files = []
        for raw_path in updated.get("expected_files") or []:
            path = strip_current_directory_prefix(
                str(raw_path or "").strip().rstrip("/")
            )
            if not path:
                continue
            if (
                path in stale_paths
                and path not in concrete_op_paths
                and path not in referenced_paths
            ):
                removed.append(path)
                changed = True
                continue
            expected_files.append(path)
        updated["expected_files"] = list(dict.fromkeys(expected_files))
        normalized.append(updated)

    return normalized, {
        "changed": changed,
        "reason": (
            "pruned_unmaterialized_expected_files"
            if changed
            else "no_speculative_expected_files_removed"
        ),
        "removed_expected_files": sorted(set(removed)),
        "concrete_op_paths": sorted(concrete_op_paths),
        "preserved_referenced_expected_files": sorted(referenced_paths),
    }


def malformed_verification_reasons(extracted_plan: Any) -> list[str]:
    """Name each step whose verification obligation is not a shell string.

    Later stages either render such a value as command text or drop it, so it
    is refused here. An empty container states no check and stays null.
    """

    if not isinstance(extracted_plan, list):
        return []
    return [
        f"step {index} verification is a JSON {type(step['verification']).__name__}; "
        f"{VERIFICATION_SHAPE_RULE}"
        for index, step in enumerate(extracted_plan, start=1)
        if isinstance(step, dict)
        and step.get("verification")
        and not isinstance(step["verification"], str)
    ]
