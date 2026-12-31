"""Step execution and repair support helpers for orchestration."""

from __future__ import annotations

import shlex
from typing import Any, Callable, Dict, Optional

from app.services.orchestration.error_handler import error_handler
from app.services.orchestration.operations.file_ops_contract import (
    operation_has_file_op_path,
)

_SHELL_BUILTIN_COMMAND_TOKENS = frozenset(
    {
        "alias",
        "bg",
        "break",
        "cd",
        "command",
        "continue",
        "declare",
        "dirs",
        "echo",
        "eval",
        "exec",
        "exit",
        "export",
        "false",
        "fg",
        "hash",
        "jobs",
        "let",
        "local",
        "popd",
        "printf",
        "pushd",
        "pwd",
        "read",
        "readonly",
        "return",
        "set",
        "shift",
        "source",
        "test",
        "times",
        "trap",
        "true",
        "type",
        "ulimit",
        "umask",
        "unalias",
        "unset",
    }
)
_COMMON_PROJECT_COMMAND_TOKENS = frozenset(
    {
        "bash",
        "bun",
        "cargo",
        "cat",
        "chmod",
        "cp",
        "deno",
        "git",
        "go",
        "grep",
        "make",
        "mkdir",
        "mv",
        "node",
        "npm",
        "npx",
        "pip",
        "pip3",
        "pnpm",
        "poetry",
        "pytest",
        "python",
        "python3",
        "rm",
        "rg",
        "ruff",
        "sed",
        "sh",
        "touch",
        "uv",
        "yarn",
    }
)


def _shell_executable_token(command_text: str) -> Optional[str]:
    try:
        tokens = shlex.split(str(command_text or "").strip(), posix=True)
    except ValueError:
        return None

    for token in tokens:
        if not token or "=" in token and token.split("=", 1)[0].isidentifier():
            continue
        return token
    return None


def is_runnable_shell_command_fix(command_text: str) -> bool:
    token = _shell_executable_token(command_text)
    if not token:
        return False
    if "/" in token:
        return token.startswith("./") or token.startswith("scripts/")
    return (
        token in _SHELL_BUILTIN_COMMAND_TOKENS
        or token in _COMMON_PROJECT_COMMAND_TOKENS
    )


def execution_step_invariant_violation(step: Dict[str, Any]) -> Optional[str]:
    """Return the smallest execution refusal for a non-runnable step.

    Accepted Plans may intentionally use deterministic file operations with no
    shell command. Everything else must carry a typed command array with at
    least one non-blank command. This is an execution invariant, not a second
    Plan validation pipeline.
    """

    commands = step.get("commands", [])
    ops = step.get("ops", [])
    has_file_ops = isinstance(ops, list) and any(
        operation_has_file_op_path(operation) for operation in ops
    )
    if not isinstance(commands, list):
        return "commands must be an array"
    if any(not isinstance(command, str) for command in commands):
        return "commands must contain only strings"
    if not has_file_ops and not any(command.strip() for command in commands):
        return "step has no runnable command or deterministic file operation"
    return None


def coerce_execution_step_result(
    raw_result: Dict[str, Any],
    *,
    expected_files: Optional[list[str]] = None,
    extract_structured_text: Callable[[Any], str],
) -> Dict[str, Any]:
    """Recover a structured step result when the model returned prose instead of JSON."""
    result = dict(raw_result or {})

    output_text = extract_structured_text(result.get("output", ""))

    if isinstance(result.get("output"), dict):
        return result

    success, parsed_data, _strategy_info = error_handler.attempt_json_parsing(
        output_text, context="execution"
    )
    if success and isinstance(parsed_data, dict):
        merged = dict(result)
        merged.update(parsed_data)
        return merged

    normalized = (output_text or "").strip()
    lowered = normalized.lower()
    if not normalized:
        return result

    success_markers = (
        "status:** success",
        "status: success",
        "step complete",
        "verification results:",
        "files changed:",
        "dependencies installed:",
    )
    failure_markers = (
        "status:** failed",
        "status: failed",
        "error:",
        "failed:",
    )

    coerced = dict(result)
    if any(marker in lowered for marker in success_markers):
        coerced["status"] = "success"
        coerced["output"] = normalized
        coerced.setdefault("verification_output", normalized[:1000])
        coerced.setdefault("files_changed", list(expected_files or []))
        coerced.setdefault("error", "")
        return coerced

    if any(marker in lowered for marker in failure_markers):
        coerced["status"] = "failed"
        coerced["output"] = normalized
        coerced.setdefault("verification_output", normalized[:1000])
        coerced.setdefault("error", normalized[:1000])
        return coerced

    return result
