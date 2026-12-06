"""Structured operation repair helpers for execution debugging."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Mapping

from app.services.orchestration.operations.file_ops_contract import (
    normalize_file_op_shape,
    validate_file_op_shape,
)

WRAPPED_ASSISTANT_TEXT_KEYS = (
    "finalAssistantVisibleText",
    "final_assistant_visible_text",
    "assistant_visible_text",
)


def extract_wrapped_assistant_text(parsed_data: dict[str, Any]) -> str | None:
    """Return assistant-visible repair text from runtime envelope objects."""

    for key in WRAPPED_ASSISTANT_TEXT_KEYS:
        value = parsed_data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def normalize_replacement_ops(parsed_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize typed replacement operations from a debug repair payload."""

    raw_ops: Any = None
    if isinstance(parsed_data.get("ops"), list):
        raw_ops = parsed_data.get("ops")
    elif isinstance(parsed_data.get("replacement_ops"), list):
        raw_ops = parsed_data.get("replacement_ops")
    elif isinstance(parsed_data.get("replacement_op"), dict):
        raw_ops = [parsed_data.get("replacement_op")]
    elif isinstance(parsed_data.get("op"), dict):
        raw_ops = [parsed_data.get("op")]

    if not raw_ops:
        return []

    normalized_ops: list[dict[str, Any]] = []
    for operation in raw_ops:
        if not isinstance(operation, dict):
            return []
        normalized = normalize_file_op_shape(operation)
        if not validate_file_op_shape(normalized):
            return []
        normalized_ops.append(normalized)
    return normalized_ops


@dataclass(frozen=True)
class AttemptAppendedTest:
    """An existing test file as ``protected baseline`` + ``attempt appends``.

    P46C-01-C4: evidence only.  It narrows what a Debug Repair may change in a
    file the accepted Plan may already mutate; it grants no path authority.
    """

    baseline: bytes
    appended: bytes

    @property
    def content(self) -> bytes:
        return self.baseline + self.appended

    @property
    def first_appended_line(self) -> int:
        return self.baseline.count(b"\n") + 1


def replace_in_attempt_appended_test(
    owned: AttemptAppendedTest, current: bytes, operation: Mapping[str, Any]
) -> tuple[bytes, str | None]:
    """Resulting file bytes of one repair op, or why it may not be applied.

    Only an exact ``replace_in_file`` whose target occurs once in the whole
    file and lies entirely in the appended bytes is allowed.  The result must
    keep every baseline byte and baseline top-level statement, and must not add,
    remove or rename a top-level statement or change its number of assertions:
    text inserted at the boundary could otherwise extend a baseline test, a new
    binding could disable one, and an appended requirement could be dropped.
    This does not judge whether a changed expectation is correct.
    """

    old, new = operation.get("old"), operation.get("new")
    if (
        operation.get("op") != "replace_in_file"
        or "selector" in operation
        or not isinstance(old, str)
        or not isinstance(new, str)
        or not old
    ):
        return current, "appended_test_operation_not_allowed"
    try:
        target, replacement = old.encode("utf-8"), new.encode("utf-8")
    except UnicodeEncodeError:
        return current, "appended_test_operation_not_allowed"
    start = current.find(target)
    if start < 0:
        return current, "appended_test_target_missing"
    if start != current.rfind(target):
        return current, "appended_test_target_ambiguous"
    if start < len(owned.baseline):
        return current, "protected_baseline_content"
    updated = current[:start] + replacement + current[start + len(target) :]
    try:
        baseline_body = ast.parse(owned.baseline).body
        before, after = ast.parse(current).body, ast.parse(updated).body
    except (SyntaxError, ValueError, RecursionError):
        return current, "appended_test_structure_changed"
    protected = len(baseline_body)
    if [ast.dump(node) for node in after[:protected]] != [
        ast.dump(node) for node in baseline_body
    ]:
        return current, "protected_baseline_content"
    if [_statement_identity(node) for node in after] != [
        _statement_identity(node) for node in before
    ]:
        return current, "appended_test_structure_changed"
    return updated, None


def _statement_identity(node: ast.stmt) -> tuple[Any, ...]:
    if not isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assign)
    ):
        # Imports, annotated assignments and blocks can rebind a baseline name.
        return (ast.dump(node),)
    return (
        type(node),
        getattr(node, "name", None),
        [ast.dump(target) for target in getattr(node, "targets", ())],
        sum(isinstance(child, ast.Assert) for child in ast.walk(node)),
    )
