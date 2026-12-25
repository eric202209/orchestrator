"""Workspace isolation, path normalization, and write-scope audit helpers."""

from __future__ import annotations

import ast
import hashlib
import logging
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.orchestration.state.persistence import record_live_log

from app.services.orchestration.operations.file_ops_contract import (
    CONTENT_FILE_OPS,
    SUPPORTED_FILE_OPS,
    expected_file_op_keys,
    normalize_file_op_shape,
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
)


class TaskWorkspaceViolationError(ValueError):
    """Raised when a planned command escapes the task workspace."""


class TaskOperationContractViolation(ValueError):
    """Raised when a structured operation has an invalid contract shape."""


class TaskVerificationShapeViolation(TaskOperationContractViolation):
    """Raised when a step's verification obligation is not a shell string."""


_ALLOWED_ABSOLUTE_SINK_PATHS = frozenset(
    {
        "/dev/null",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/stdin",
    }
)
_TRANSIENT_EXPECTED_FILE_PARTS = frozenset(
    {
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
    }
)
_WORKSPACE_STEM = "vault/projects"
_CREATE_FILE_PLACEHOLDER_OLD_VALUES = frozenset(
    {
        "",
        "# Your code here",
        "# Add your utility functions here",
    }
)


def _relative_path_text(path: Path) -> str:
    """Render workspace-relative paths consistently across host platforms."""

    return path.as_posix()


def strip_heredoc_bodies(command_text: str) -> str:
    """Replace heredoc bodies so shell validation only sees the outer command."""

    return re.sub(
        r"<<\s*['\"]?([A-Za-z0-9_-]+)['\"]?.*?\n.*?\n\1",
        "<<HEREDOC",
        command_text or "",
        flags=re.DOTALL,
    )


def is_quoted_route_literal(
    token: str, original_command: str, segment_command: Optional[str]
) -> bool:
    """Treat quoted grep route patterns like '/refresh' as literals, not paths."""

    if segment_command not in {"grep", "egrep", "fgrep", "rg", "ripgrep"}:
        return False

    if not re.fullmatch(r"/[A-Za-z0-9._:/-]+", token):
        return False

    return f"'{token}'" in original_command or f'"{token}"' in original_command


def is_quoted_sed_address_literal(
    token: str, original_command: str, segment_command: Optional[str]
) -> bool:
    """Treat quoted sed address scripts like '/pattern/d' as scripts, not paths."""

    if segment_command != "sed":
        return False
    if not re.fullmatch(r"/[^/\n]+/[A-Za-z]", token):
        return False
    return f"'{token}'" in original_command or f'"{token}"' in original_command


def normalize_path_reference(path_text: str, project_dir: Path) -> str:
    raw = (path_text or "").strip().strip("\"'")
    if not raw:
        raise TaskWorkspaceViolationError("Empty path reference is not allowed")
    if raw.startswith("~"):
        raise TaskWorkspaceViolationError(
            f"Home-directory path is not allowed in task workspace: {raw}"
        )
    if raw in _ALLOWED_ABSOLUTE_SINK_PATHS:
        return raw

    candidate = Path(raw)
    resolved = (
        candidate.resolve()
        if candidate.is_absolute()
        else (project_dir / candidate).resolve()
    )

    if not resolved.is_relative_to(project_dir):
        raise TaskWorkspaceViolationError(
            f"Path escapes task workspace: {raw} -> {resolved}"
        )

    relative = os.path.relpath(resolved, project_dir)
    return "." if relative == "." else _relative_path_text(Path(relative))


def looks_like_plain_english_instruction(command: str) -> bool:
    text = (command or "").strip()
    if not text:
        return False

    if any(symbol in text for symbol in ("&&", "||", "|", ";", "$(", "`", ">", "<")):
        return False

    tokens = text.split()
    if len(tokens) < 3:
        return False

    first = tokens[0]
    if first != first.capitalize():
        return False

    known_shell_starts = {
        "python",
        "python3",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "bash",
        "sh",
        "cd",
        "mkdir",
        "rm",
        "mv",
        "cp",
        "cat",
        "echo",
        "grep",
        "rg",
        "test",
        "curl",
        "wget",
        "git",
        "pytest",
        "uv",
        "make",
        "cargo",
        "go",
        "java",
        "javac",
    }
    if first.lower() in known_shell_starts:
        return False

    return any(
        word.lower() in {"verify", "check", "ensure", "confirm", "validate", "exposes"}
        for word in tokens[:3]
    )


def _looks_like_path_traversal_token(token: str) -> bool:
    """Return True only for shell-token path traversal, not embedded source code."""

    stripped = (token or "").strip().strip("\"'")
    if not stripped:
        return False
    if any(char.isspace() for char in stripped):
        return False
    if any(char in stripped for char in "(){};,`"):
        return False
    if stripped in {"..", "../", "./.."}:
        return True
    return bool(re.fullmatch(r"\.\.(?:/[A-Za-z0-9._@:+-]+)+/?", stripped))


def _looks_like_home_path_token(token: str) -> bool:
    """Return True for shell-token home paths without flagging source text."""

    stripped = (token or "").strip().strip("\"'")
    if not stripped:
        return False
    if any(char.isspace() for char in stripped):
        return False
    if any(char in stripped for char in "(){};,`<>"):
        return False
    return stripped == "~" or bool(re.fullmatch(r"~[A-Za-z0-9_-]*/.+", stripped))


def _repair_workspace_relative_cd_target(path_text: str, project_dir: Path) -> str:
    """Rewrite mistaken `../name` cd targets back into the current workspace.

    This is intentionally narrow:
    - only one-segment paths like `../backend`
    - only when `<project_dir>/<name>` exists
    - only when a real sibling `<project_dir.parent>/<name>` does not exist
    """

    raw = (path_text or "").strip().strip("\"'")
    if not raw.startswith("../"):
        return path_text

    candidate_name = raw[3:].strip("/")
    if not candidate_name or "/" in candidate_name:
        return path_text

    in_workspace_candidate = project_dir / candidate_name
    sibling_candidate = project_dir.parent / candidate_name

    if in_workspace_candidate.exists() and not sibling_candidate.exists():
        return candidate_name

    return path_text


def _normalize_cd_target_for_cwd(
    path_text: str, current_dir: Path, project_dir: Path
) -> str:
    raw = (path_text or "").strip().strip("\"'")
    if not raw:
        raise TaskWorkspaceViolationError("Empty cd target is not allowed")
    if raw.startswith("~"):
        raise TaskWorkspaceViolationError(
            f"Home-directory path is not allowed in task workspace: {raw}"
        )

    repaired = _repair_workspace_relative_cd_target(raw, current_dir)
    candidate = Path(repaired)
    resolved = (
        candidate.resolve()
        if candidate.is_absolute()
        else (current_dir / candidate).resolve()
    )

    if not resolved.is_relative_to(project_dir):
        raise TaskWorkspaceViolationError(
            f"Path escapes task workspace: {raw} -> {resolved}"
        )

    relative = os.path.relpath(resolved, project_dir)
    return "." if relative == "." else _relative_path_text(Path(relative))


def _rewrite_safe_cd_chain(command: str, project_dir: Path) -> str:
    """Rewrite chained `cd` segments into root-relative workspace-safe hops."""

    if "&&" not in command:
        return command

    segments = [segment.strip() for segment in command.split("&&")]
    if len(segments) <= 1:
        return command

    current_dir = project_dir
    rewritten_segments: List[str] = []
    changed = False
    cd_only_pattern = re.compile(r"^cd\s+(.+?)\s*$")

    for raw_segment in segments:
        if not raw_segment:
            continue
        match = cd_only_pattern.match(raw_segment)
        if not match:
            rewritten_segments.append(raw_segment)
            continue
        normalized_target = _normalize_cd_target_for_cwd(
            match.group(1), current_dir, project_dir
        )
        current_dir = (project_dir / normalized_target).resolve()
        if normalized_target == ".":
            changed = True
            continue
        rewritten_segment = f"cd {shlex.quote(normalized_target)}"
        rewritten_segments.append(rewritten_segment)
        if rewritten_segment != raw_segment:
            changed = True

    if not changed:
        return command
    return " && ".join(rewritten_segments)


def _repair_unclosed_python_c_outer_quote(command: str) -> str:
    stripped = (command or "").strip()
    if not re.match(r"^python3?\s+-c\s+\"", stripped):
        return command

    escaped = False
    double_quote_count = 0
    for char in stripped:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            double_quote_count += 1

    if double_quote_count % 2 == 1:
        return f'{command}"'
    return command


def _rewrite_inline_exception_assertion(script: str) -> str:
    patterns = (
        re.compile(
            r";\s*try:\s*(?P<call>[^;]+?)\s*;\s*assert\s+False"
            r"(?:\s*,\s*(?P<message>'[^']*'|\"[^\"]*\"))?"
            r"\s+except\s+(?P<exception>[A-Za-z_][A-Za-z0-9_.]*):\s*pass\s*$"
        ),
        re.compile(
            r";\s*try:\s*(?P<call>[^;]+?)\s*;\s*except\s+"
            r"(?P<exception>[A-Za-z_][A-Za-z0-9_.]*):\s*pass"
            r"\s+else:\s*assert\s+False\s*$"
        ),
    )
    match = next(
        (
            candidate
            for pattern in patterns
            if (candidate := pattern.search(script or ""))
        ),
        None,
    )
    if not match:
        return script

    try:
        parsed = ast.parse(match.group("call"), mode="eval")
    except SyntaxError:
        return script
    if not isinstance(parsed.body, ast.Call) or parsed.body.keywords:
        return script

    function_expr = ast.unparse(parsed.body.func)
    args = [ast.unparse(arg) for arg in parsed.body.args]
    call_args = ", ".join([function_expr, *args])
    replacement = (
        f"; import unittest; unittest.TestCase().assertRaises("
        f"{match.group('exception')}, {call_args})"
    )
    return script[: match.start()] + replacement


def _repair_python_c_inline_exception_assertion(command: str) -> str:
    stripped = (command or "").strip()
    if not re.match(r"^python3?\s+-c\s+", stripped):
        return command
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return command
    if len(tokens) != 3 or tokens[0] not in {"python", "python3"} or tokens[1] != "-c":
        return command

    rewritten = _rewrite_inline_exception_assertion(tokens[2])
    if rewritten == tokens[2]:
        return command
    return f"{tokens[0]} -c {shlex.quote(rewritten)}"


def _normalize_write_pseudo_command(command: str, project_dir: Path) -> Optional[str]:
    """Normalize `write path: description` pseudo-commands without parsing prose as shell."""

    match = re.match(
        r"^\s*write\s+([^:]+?)\s*:\s*(.+)$", command or "", flags=re.DOTALL
    )
    if not match:
        return None

    target_path = normalize_path_reference(match.group(1), project_dir)
    description = match.group(2).strip()
    if not description:
        raise TaskWorkspaceViolationError(
            f"Write pseudo-command is missing a file description: {command}"
        )

    normalized_target = "." if target_path == "." else target_path
    return f"write {normalized_target}: {description}"


def is_workspace_cd_escape(command: str, project_dir: str | Path) -> bool:
    """Detect commands that try to cd into the already-active workspace root."""

    text = str(command or "")
    if not text:
        return False

    cd_workspace_fragment = re.compile(
        r"\bcd\s+(?:--\s+)?[\"']?[^;&|`$()<>]*" + re.escape(_WORKSPACE_STEM),
    )
    if cd_workspace_fragment.search(text):
        return True

    project_dir_text = str(project_dir).replace("\\", "/").rstrip("/")
    if not project_dir_text:
        return False

    cd_project_dir = re.compile(
        r"\bcd\s+(?:--\s+)?[\"']?" + re.escape(project_dir_text) + r"(?:[\"'\s;&|/]|$)"
    )
    return bool(cd_project_dir.search(text.replace("\\", "/")))


def assert_no_workspace_cd_escape(command: str, project_dir: str | Path) -> None:
    if is_workspace_cd_escape(command, project_dir):
        raise TaskWorkspaceViolationError(
            "Command tried to cd into the workspace path. Commands already execute "
            "from the workspace root; use relative paths from the workspace root "
            "instead and do not cd into vault/projects or the absolute workspace path."
        )


def normalize_command(command: str, project_dir: Path) -> str:
    normalized = (command or "").strip()
    if not normalized:
        raise TaskWorkspaceViolationError("Empty command is not allowed")
    assert_no_workspace_cd_escape(normalized, project_dir)

    write_pseudo_command = _normalize_write_pseudo_command(normalized, project_dir)
    if write_pseudo_command is not None:
        return write_pseudo_command

    if looks_like_plain_english_instruction(normalized):
        return normalized

    normalized = _repair_unclosed_python_c_outer_quote(normalized)
    normalized = _repair_python_c_inline_exception_assertion(normalized)
    current = _rewrite_safe_cd_chain(normalized, project_dir)
    cd_pattern = re.compile(r"^\s*cd\s+([^;&|]+?)\s*&&\s*(.+)$")
    while True:
        match = cd_pattern.match(current)
        if not match:
            break
        raw_target = _repair_workspace_relative_cd_target(match.group(1), project_dir)
        target = normalize_path_reference(raw_target, project_dir)
        remainder = match.group(2).strip()
        if target in (".", "./"):
            current = remainder
        else:
            rewritten = f"cd {shlex.quote(target)} && {remainder}"
            if rewritten == current:
                break
            current = rewritten

    abs_path_matches = []
    path_scan_target = strip_heredoc_bodies(current)
    segment_command: Optional[str] = None
    try:
        split_tokens = shlex.split(path_scan_target, posix=True)
    except ValueError as exc:
        raise TaskWorkspaceViolationError(
            f"Command contains malformed shell quoting: {normalized}"
        ) from exc
    for token in split_tokens:
        if token in {"&&", "||", "|", ";"}:
            segment_command = None
            continue

        if segment_command is None:
            segment_command = token

        if _looks_like_path_traversal_token(token):
            raise TaskWorkspaceViolationError(
                f"Parent-directory traversal is not allowed: {normalized}"
            )
        if _looks_like_home_path_token(token):
            raise TaskWorkspaceViolationError(
                f"Home-directory paths are not allowed: {normalized}"
            )

        if not token.startswith("/"):
            continue
        if any(char in token for char in "<>"):
            continue
        if is_quoted_route_literal(token, current, segment_command):
            continue
        if is_quoted_sed_address_literal(token, current, segment_command):
            continue
        if not re.fullmatch(r"/[A-Za-z0-9._/@:+-]+(?:/[A-Za-z0-9._@:+-]+)*/*", token):
            continue
        abs_path_matches.append(token)

    abs_paths = sorted(set(abs_path_matches), key=len, reverse=True)
    for abs_path in abs_paths:
        replacement = normalize_path_reference(abs_path, project_dir)
        replacement = "." if replacement == "." else f"./{replacement}"
        current = current.replace(abs_path, replacement)

    current_traversal_target = strip_heredoc_bodies(current)
    try:
        current_tokens = shlex.split(current_traversal_target, posix=True)
    except ValueError as exc:
        raise TaskWorkspaceViolationError(
            f"Command contains malformed shell quoting after normalization: {current}"
        ) from exc
    if any(
        _looks_like_path_traversal_token(token) or _looks_like_home_path_token(token)
        for token in current_tokens
    ):
        raise TaskWorkspaceViolationError(
            f"Command still contains unsafe path traversal: {current}"
        )

    return current


def normalize_expected_files(
    expected_files: Optional[List[str]],
    project_dir: Path,
    logger_obj: logging.Logger,
    step_index: Optional[int] = None,
) -> List[str]:
    normalized_files: List[str] = []
    for file_path in expected_files or []:
        raw_file_path = str(file_path).strip()
        if not raw_file_path:
            continue
        if any(char in raw_file_path for char in "<>"):
            logger_obj.warning(
                "[ISOLATION] Skipping suspicious expected_files entry that looks like markup: %s",
                raw_file_path,
            )
            continue
        try:
            normalized = normalize_path_reference(raw_file_path, project_dir)
            normalized = "." if normalized == "." else normalized
            if any(
                part in _TRANSIENT_EXPECTED_FILE_PARTS
                for part in Path(normalized).parts
            ):
                step_label = f"step {step_index} " if step_index is not None else ""
                logger_obj.warning(
                    "[ISOLATION] Skipping %sexpected_files transient artifact: %s",
                    step_label,
                    raw_file_path,
                )
                continue
            normalized_files.append(normalized)
        except TaskWorkspaceViolationError as exc:
            step_label = f"step {step_index} " if step_index is not None else ""
            logger_obj.warning(
                "[ISOLATION] Skipping %sexpected_files entry outside workspace: %s (%s)",
                step_label,
                raw_file_path,
                exc,
            )
    return normalized_files


def normalize_file_ops(
    ops: Any,
    project_dir: Path,
    step_index: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Normalize structured file operations while preserving file content."""

    if ops is None:
        return []
    if not isinstance(ops, list):
        raise TaskOperationContractViolation("ops must be a JSON array")

    normalized_ops: List[Dict[str, Any]] = []
    step_label = f"step {step_index}" if step_index is not None else "step"
    for op_index, operation in enumerate(ops, start=1):
        if not isinstance(operation, dict):
            raise TaskOperationContractViolation(
                f"{step_label} op {op_index} must be an object"
            )
        raw_op_keys = list(operation.keys())
        operation = normalize_file_op_shape(operation)
        op_name = str(operation.get("op") or "").strip()
        if op_name not in SUPPORTED_FILE_OPS:
            raise TaskOperationContractViolation(
                f"{step_label} op {op_index} has unsupported op: {op_name or '<empty>'}"
            )
        expected_keys = expected_file_op_keys(op_name)
        semantic_replace = op_name == "replace_in_file" and set(operation.keys()) == {
            "op",
            "path",
            "selector",
            "new",
        }
        if not semantic_replace and set(operation.keys()) != expected_keys:
            raise TaskOperationContractViolation(
                f"{step_label} op {op_index} must contain keys: "
                f"{sorted(expected_keys)}, got raw keys: {raw_op_keys}"
            )
        raw_path = str(operation.get("path") or "").strip()
        if not raw_path:
            raise TaskOperationContractViolation(
                f"{step_label} op {op_index} missing path"
            )
        normalized_operation: Dict[str, Any] = {
            "op": op_name,
            "path": normalize_path_reference(raw_path, project_dir),
        }
        if op_name in CONTENT_FILE_OPS:
            content = operation.get("content")
            if not isinstance(content, str):
                raise TaskOperationContractViolation(
                    f"{step_label} op {op_index} content must be a string"
                )
            normalized_operation["content"] = content
        elif op_name == "replace_in_file":
            new = operation.get("new")
            if not isinstance(new, str):
                raise TaskOperationContractViolation(
                    f"{step_label} op {op_index} new must be a string"
                )
            if semantic_replace:
                normalized_operation["selector"] = operation["selector"]
                normalized_operation["new"] = new
                normalized_ops.append(normalized_operation)
                continue
            old = operation.get("old")
            if not isinstance(old, str):
                raise TaskOperationContractViolation(
                    f"{step_label} op {op_index} old must be a string"
                )
            target_path = (project_dir / normalized_operation["path"]).resolve()
            target_is_missing_or_empty = not target_path.exists() or (
                target_path.is_file() and target_path.stat().st_size == 0
            )
            if (
                target_is_missing_or_empty
                and old.strip() in _CREATE_FILE_PLACEHOLDER_OLD_VALUES
                and new.strip()
            ):
                normalized_operation["op"] = "write_file"
                normalized_operation["content"] = new
                normalized_ops.append(normalized_operation)
                continue
            normalized_operation["old"] = old
            normalized_operation["new"] = new
        normalized_ops.append(normalized_operation)
    return normalized_ops


def _normalize_rollback_field(
    value: Any, project_dir: Path, step_label: str
) -> Optional[str]:
    """One rollback command; a list keeps the workspace root for each item."""

    if not isinstance(value, list):
        return str(value or "").strip() or None
    normalized_parts: List[str] = []
    for item_index, item in enumerate(value, start=1):
        raw_item = str(item).strip()
        if not raw_item:
            continue
        try:
            normalized_parts.append(normalize_command(raw_item, project_dir))
        except TaskWorkspaceViolationError as exc:
            raise TaskWorkspaceViolationError(
                f"{step_label} rollback item {item_index} blocked: {exc}. "
                f"Offending command: {raw_item}"
            ) from exc
    return " && ".join(f"( {item} )" for item in normalized_parts) or None


def normalize_step(
    step: Dict[str, Any],
    project_dir: Path,
    logger_obj: logging.Logger,
    step_index: Optional[int] = None,
) -> Dict[str, Any]:
    step_label = f"step {step_index}" if step_index is not None else "step"

    normalized_step = dict(step)
    if step_index is not None and "step_number" not in normalized_step:
        # Provider-facing step numbering is positional metadata. Keep the
        # canonical field for persisted and execution compatibility, but do
        # not require compact stored plans to re-emit it.
        normalized_step["step_number"] = step_index
    normalized_commands = []
    for command_index, command in enumerate(step.get("commands", []) or [], start=1):
        raw_command = str(command)
        if not raw_command.strip():
            logger_obj.warning(
                "[ISOLATION] Skipping blank command in %s command %s",
                step_label,
                command_index,
            )
            continue
        try:
            normalized_commands.append(normalize_command(raw_command, project_dir))
        except TaskWorkspaceViolationError as exc:
            raise TaskWorkspaceViolationError(
                f"{step_label} command {command_index} blocked: {exc}. "
                f"Offending command: {raw_command}"
            ) from exc
    normalized_step["commands"] = normalized_commands

    verification = step.get("verification")
    if verification and not isinstance(verification, str):
        # Neither joined into a command nor dropped: the obligation is refused
        # with its own cause.
        raise TaskVerificationShapeViolation(
            f"{step_label} verification is a JSON {type(verification).__name__}; "
            "`verification` must be a single shell string or null"
        )
    raw_verification = verification.strip() if verification else None
    if raw_verification:
        try:
            normalized_step["verification"] = normalize_command(
                raw_verification, project_dir
            )
        except TaskWorkspaceViolationError as exc:
            raise TaskWorkspaceViolationError(
                f"{step_label} verification blocked: {exc}. "
                f"Offending command: {raw_verification}"
            ) from exc
    else:
        normalized_step["verification"] = None

    raw_rollback = _normalize_rollback_field(
        step.get("rollback"), project_dir, step_label
    )
    if raw_rollback:
        try:
            normalized_step["rollback"] = normalize_command(raw_rollback, project_dir)
        except TaskWorkspaceViolationError as exc:
            raise TaskWorkspaceViolationError(
                f"{step_label} rollback blocked: {exc}. "
                f"Offending command: {raw_rollback}"
            ) from exc
    else:
        normalized_step["rollback"] = None

    normalized_step["expected_files"] = normalize_expected_files(
        step.get("expected_files", []), project_dir, logger_obj, step_index
    )
    normalized_step["ops"] = normalize_file_ops(
        step.get("ops", []), project_dir, step_index
    )
    return normalized_step


def normalize_plan(
    plan: List[Dict[str, Any]], project_dir: Path, logger_obj: logging.Logger
) -> List[Dict[str, Any]]:
    normalized_plan: List[Dict[str, Any]] = []
    for index, step in enumerate(plan or [], start=1):
        normalized_step = normalize_step(step, project_dir, logger_obj, index)
        if normalized_step != step:
            logger_obj.info(
                "[ISOLATION] Normalized step %s to stay within task workspace", index
            )
        normalized_plan.append(normalized_step)
    return normalized_plan


_CHECKSUM_IGNORED = frozenset(
    {
        "node_modules",
        ".git",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        ".agent",
    }
)


def link_to_project_file(path: Path, project_dir: Path) -> str | None:
    """The project file a symlink stands for, relative to the project.

    Such a link has no content of its own: a change to the file is one change.
    """

    if not path.is_symlink():
        return None
    target = Path(os.path.realpath(path))
    root = Path(os.path.realpath(project_dir))
    return target.relative_to(root).as_posix() if target.is_relative_to(root) else None


def compute_workspace_checksum(project_dir: Path) -> Dict[str, str]:
    """SHA-256 checksum of every tracked file; used for pre-task audit."""
    checksums: Dict[str, str] = {}
    if not project_dir.exists():
        return checksums
    for path in sorted(project_dir.rglob("*")):
        if not path.is_file() and not path.is_symlink():
            continue
        relative = path.relative_to(project_dir)
        if any(part in _CHECKSUM_IGNORED for part in relative.parts):
            continue
        try:
            target = link_to_project_file(path, project_dir)
            if not path.is_file() or (
                target and not _CHECKSUM_IGNORED.intersection(Path(target).parts)
            ):
                # The file is observed under its own path; here only the link is.
                # A link to a directory or to nothing has no content either.
                checksums[relative.as_posix()] = f"link:{os.readlink(path)}"
                continue
            checksums[relative.as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        except OSError:
            pass
    return checksums


def has_recent_file_activity(project_dir: Path, since_epoch: float) -> bool:
    """Cheap positive-evidence check: any file under ``project_dir`` touched
    at/after ``since_epoch``.

    Phase 22C-0: used as a fallback verification signal when OpenClaw's own
    ``workspaceDir`` report is absent from a completed result, so a
    completion is never accepted on missing evidence alone. Deliberately
    cheaper than `compute_workspace_checksum` (no hashing, short-circuits on
    the first match, prunes ignored directories during the walk) since it
    only needs to run on that already-exceptional path.
    """

    if not project_dir.exists():
        return False
    for root, dirnames, filenames in os.walk(project_dir):
        dirnames[:] = [d for d in dirnames if d not in _CHECKSUM_IGNORED]
        for name in filenames:
            try:
                if os.stat(os.path.join(root, name)).st_mtime >= since_epoch:
                    return True
            except OSError:
                continue
    return False


_SCOPE_NOISE_SUFFIXES = frozenset({".lock", ".log"})
_SCOPE_NOISE_NAMES = frozenset({"package-lock.json", "yarn.lock", "pnpm-lock.yaml"})


def _is_scope_noise(rel_path: str) -> bool:
    path = Path(rel_path)
    return path.name in _SCOPE_NOISE_NAMES or path.suffix in _SCOPE_NOISE_SUFFIXES


def detect_scope_violations(
    project_dir: Path,
    expected_files: List[str],
    pre_checksum: Dict[str, str],
    *,
    accepted_path_authority: AcceptedPathAuthority | None = None,
) -> List[str]:
    """Return paths written or modified outside accepted authority since pre_checksum.

    When an AcceptedPathAuthority is supplied, it is the only authorization
    input.  ``expected_files`` remains a compatibility input for observation
    callers outside the accepted-plan execution path.
    """
    if accepted_path_authority is None:
        allowed = {
            Path(strip_current_directory_prefix(f)).as_posix()
            for f in (expected_files or [])
        }
    else:
        allowed = {
            grant.path.value
            for grant in accepted_path_authority.grants
            if grant.grant_class
            in {
                GrantClass.EXISTING_MUTABLE,
                GrantClass.CREATION_AUTHORIZED,
                GrantClass.DELETION_AUTHORIZED,
            }
        }
    post_checksum = compute_workspace_checksum(project_dir)
    violations: List[str] = []
    for rel_path, checksum in post_checksum.items():
        # Observed paths are already workspace-relative POSIX identities; the
        # APA keeps ``.env``/``.github`` names, so no stripping (P48-ARCH-04).
        if rel_path in allowed:
            continue
        if _is_scope_noise(rel_path):
            continue
        if rel_path not in pre_checksum or pre_checksum[rel_path] != checksum:
            violations.append(rel_path)
    return sorted(violations)


def detect_post_structured_op_mutations(
    project_dir: Path, post_ops_checksum: Dict[str, str]
) -> List[str]:
    """GR11: paths changed since the step's structured ops were applied.

    ``post_ops_checksum`` is taken after ``execute_file_ops`` and before the
    free-form runtime dispatch, so any change here was made by the runtime,
    not by the admitted structured operation.  Same noise exclusions as
    ``detect_scope_violations``.
    """
    post_checksum = compute_workspace_checksum(project_dir)
    changed: List[str] = []
    for rel_path, checksum in post_checksum.items():
        if _is_scope_noise(rel_path):
            continue
        if post_ops_checksum.get(rel_path) != checksum:
            changed.append(rel_path)
    for rel_path in post_ops_checksum:
        if rel_path not in post_checksum and not _is_scope_noise(rel_path):
            changed.append(rel_path)
    return sorted(changed)


def summarize_step_changes(
    pre_checksum: Dict[str, str],
    project_dir: Path,
) -> List[str]:
    """CoVe helper: list files created, modified, or deleted since pre_checksum."""
    post_checksum = compute_workspace_checksum(project_dir)
    changed: List[str] = []
    for rel_path, checksum in post_checksum.items():
        if rel_path not in pre_checksum or pre_checksum[rel_path] != checksum:
            changed.append(rel_path)
    for rel_path in pre_checksum:
        if rel_path not in post_checksum:
            changed.append(f"{rel_path} (deleted)")
    return sorted(changed)


def normalize_plan_with_live_logging(
    db: Any,
    session_id: int,
    task_id: int,
    plan: List[Dict[str, Any]],
    project_dir: Path,
    logger_obj: logging.Logger,
    session_instance_id: Optional[str],
    stage: str,
) -> List[Dict[str, Any]]:
    try:
        normalized = normalize_plan(plan, project_dir, logger_obj)
    except TaskOperationContractViolation as exc:
        detail = str(exc)
        logger_obj.error("[CONTRACT] %s blocked: %s", stage, detail)
        record_live_log(
            db,
            session_id,
            task_id,
            "ERROR",
            f"[CONTRACT] {stage} blocked: {detail}",
            session_instance_id=session_instance_id,
            metadata={"stage": stage, "project_dir": str(project_dir)},
        )
        raise
    except TaskWorkspaceViolationError as exc:
        detail = str(exc)
        logger_obj.error("[ISOLATION] %s blocked: %s", stage, detail)
        record_live_log(
            db,
            session_id,
            task_id,
            "ERROR",
            f"[ISOLATION] {stage} blocked: {detail}",
            session_instance_id=session_instance_id,
            metadata={"stage": stage, "project_dir": str(project_dir)},
        )
        record_live_log(
            db,
            session_id,
            task_id,
            "ERROR",
            f"[ORCHESTRATION] Task stopped because a command escaped the task workspace `{project_dir}`",
            session_instance_id=session_instance_id,
            metadata={"stage": stage},
        )
        raise

    # Security audit: high-risk commands are logged for review-policy evidence.
    # Secret file-operation targets are blocked because they risk credential
    # disclosure and are never required for generated task workspaces.
    sec_events: List[Dict[str, Any]] = []
    try:
        from app.services.orchestration.security_policy import audit_plan_commands

        sec_events = audit_plan_commands(normalized)
    except Exception:
        sec_events = []

    for event in sec_events:
        level = "WARNING" if event.get("risk_level") == "high" else "INFO"
        msg = (
            f"[SECURITY] {stage} step {event.get('step')} "
            f"pattern={event.get('pattern_name')} "
            f"risk={event.get('risk_level')}"
        )
        logger_obj.warning(msg) if level == "WARNING" else logger_obj.info(msg)
        try:
            record_live_log(
                db,
                session_id,
                task_id,
                level,
                msg,
                session_instance_id=session_instance_id,
                metadata=event,
            )
        except Exception:
            pass

    blocked_events = [
        event
        for event in sec_events
        if event.get("pattern_name") == "secret_path_write"
    ]
    if blocked_events:
        paths = sorted(
            str(event.get("path") or "<unknown>") for event in blocked_events
        )
        detail = (
            "Security policy blocked secret path write"
            f" in {stage}: {', '.join(paths)}"
        )
        logger_obj.error("[SECURITY] %s", detail)
        try:
            record_live_log(
                db,
                session_id,
                task_id,
                "ERROR",
                f"[SECURITY] {detail}",
                session_instance_id=session_instance_id,
                metadata={
                    "stage": stage,
                    "event_code": "security_policy_blocked",
                    "pattern_name": "secret_path_write",
                    "paths": paths,
                },
            )
        except Exception:
            pass
        raise TaskOperationContractViolation(detail)

    return normalized


def verify_workspace_contract(
    *,
    expected_root: Path,
    task_dir: Path,
    expected_task_subfolder: Optional[str] = None,
    allow_project_root_task_dir: bool = False,
    runtime_session_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate that orchestration and runtime agree on workspace locations."""

    expected_root = Path(expected_root).resolve()
    task_dir = Path(task_dir).resolve()
    resolved_root = expected_root
    reason: Optional[str] = None

    if expected_task_subfolder and not allow_project_root_task_dir:
        expected_task_dir = (expected_root / expected_task_subfolder).resolve()
        if task_dir != expected_task_dir:
            reason = (
                "task workspace does not match locked task subfolder"
                f" ({task_dir} != {expected_task_dir})"
            )
    elif allow_project_root_task_dir:
        if task_dir != expected_root:
            reason = (
                "task workspace must execute in canonical project root"
                f" ({task_dir} != {expected_root})"
            )
    elif not task_dir.is_relative_to(expected_root):
        reason = (
            "task workspace escapes configured project workspace"
            f" ({task_dir} not under {expected_root})"
        )
    elif task_dir != expected_root:
        resolved_root = task_dir.parent

    runtime_session_context = runtime_session_context or {}
    runtime_project_root = runtime_session_context.get("project_workspace_path")
    if (
        runtime_project_root
        and Path(str(runtime_project_root)).resolve() != expected_root
    ):
        reason = (
            "runtime project workspace path disagrees with configured project workspace"
        )

    runtime_task_dir = runtime_session_context.get(
        "task_workspace_path"
    ) or runtime_session_context.get("execution_cwd")
    if runtime_task_dir and Path(str(runtime_task_dir)).resolve() != task_dir:
        reason = (
            "runtime task workspace path disagrees with orchestration task workspace"
        )

    return {
        "ok": reason is None,
        "expected_root": str(expected_root),
        "resolved_root": str(resolved_root),
        "task_dir": str(task_dir),
        "reason": reason,
    }
