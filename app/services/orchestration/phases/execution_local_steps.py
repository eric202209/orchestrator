"""Local execution helpers for simple orchestration steps."""

from __future__ import annotations

import ast
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import settings
from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.execution.sandbox_gateway import (
    refuse_local_execution,
)
from app.services.orchestration.execution.execution_flow import (
    execute_verification_command,
    verification_refusal,
    workspace_python_command_env,
)
from app.services.orchestration.validation.local_command_policy import (
    _is_safe_local_shell_command,
    _local_shell_command_paths_are_safe,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.planning.plan_sanitizer import (
    _verification_is_meaningful,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskWorkspaceViolationError,
    assert_no_workspace_cd_escape,
    normalize_path_reference,
)
from app.services.workspace.permissions import ensure_shared_permissions


def _verification_can_replace_stale_commands(step: dict[str, Any]) -> bool:
    commands = step.get("commands")
    if not isinstance(commands, list) or not commands:
        return False
    if isinstance(step.get("ops"), list) and step.get("ops"):
        return False
    return True


_FIND_EXECUTING_OR_WRITING_ACTIONS = frozenset(
    {
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fls",
        "-fprint",
        "-fprint0",
        "-fprintf",
    }
)


def _is_read_only_inspection_command(command: str) -> bool:
    normalized = " ".join(str(command or "").strip().split())
    if not normalized:
        return False
    blocked_tokens = (" >", ">>", "&&", ";", "||", "$(", "`")
    if any(token in normalized for token in blocked_tokens):
        if normalized == "rg --files . | sort":
            return True
        return False
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False
    executable = tokens[0]
    # P46B-01: these options run or write through helper programs, so the
    # command is not read-only inspection.
    if executable == "find" and any(
        token in _FIND_EXECUTING_OR_WRITING_ACTIONS for token in tokens[1:]
    ):
        return False
    if executable in {"rg", "ripgrep"} and any(
        token.startswith(("--pre", "--hostname-bin")) for token in tokens[1:]
    ):
        return False
    if executable in {"grep", "rg", "ripgrep"}:
        path_tokens = [
            token
            for token in tokens[1:]
            if token not in {"--"}
            and not token.startswith("-")
            and "/" in token
            and not token.startswith(("~", "/"))
            and ".." not in Path(token).parts
        ]
        if executable in {"rg", "ripgrep"} and normalized.startswith("rg --files"):
            return True
        return bool(path_tokens)
    allowed_prefixes = (
        "ls",
        "find .",
        "rg --files",
        "cat ",
        "pwd",
        "true",
    )
    if not normalized.startswith(allowed_prefixes):
        return False
    if normalized == "rg --files . | sort":
        return True
    if normalized.startswith("find .") and "| head" in normalized:
        return True
    return "|" not in normalized


def _debug_ops_have_placeholder_content(
    ops: Any,
    *,
    project_dir: Path | None = None,
    change_set: dict[str, Any] | None = None,
) -> bool:
    if not isinstance(ops, list):
        return False
    for operation in ops:
        if not isinstance(operation, dict):
            continue
        op_name = str(operation.get("op") or "").strip()
        if op_name not in {"write_file", "append_file"}:
            continue
        path = str(operation.get("path") or "").strip()
        content = operation.get("content")
        if not isinstance(content, str):
            continue
        if op_name == "write_file" and project_dir is not None and change_set:
            has_placeholder_content = ValidatorService._repair_write_has_placeholder(
                path, content, Path(project_dir), change_set
            )
        else:
            has_placeholder_content = (
                ValidatorService._write_file_content_has_placeholder_implementation(
                    path, content
                )
            )
        if has_placeholder_content:
            return True
    return False


def _is_simple_verification_command(
    command: str, *, project_dir: Path | None = None
) -> bool:
    normalized = " ".join(str(command or "").strip().split())
    if not normalized:
        return False
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False
    executable = Path(tokens[0])
    if executable.is_absolute():
        try:
            if executable.resolve() != Path(sys.executable).resolve():
                return False
        except OSError:
            return False
        normalized = shlex.join([Path(sys.executable).name, *tokens[1:]])
    elif tokens[0] in {
        ".venv/bin/python",
        ".venv/bin/python3",
        "venv/bin/python",
        "venv/bin/python3",
    }:
        normalized = shlex.join([executable.name, *tokens[1:]])
    if _is_safe_compileall_command(normalized, project_dir=project_dir):
        return True
    if normalized.startswith(("python -c ", "python3 -c ")):
        return (
            _python_inline_verification_script(normalized, project_dir=project_dir)
            is not None
        )
    if normalized.startswith("node -e "):
        return _node_eval_script(normalized) is not None
    if re.search(r";|\||>|<|&|`|\$\(", normalized):
        return False
    try:
        normalized_tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return False
    executable_name = normalized_tokens[0]
    module_command = normalized_tokens[1:3]
    allowed = executable_name == "pytest"
    allowed = allowed or (
        executable_name in {"python", "python3"}
        and module_command
        in (["-m", "pytest"], ["-m", "py_compile"], ["-m", "unittest"])
    )
    allowed = allowed or normalized_tokens[:3] == ["npm", "run", "build"]
    if not allowed:
        return False
    arguments = normalized_tokens[1:]
    for argument in arguments:
        if argument.startswith("~") or Path(argument).is_absolute():
            return False
        if ".." in Path(argument).parts:
            return False
    return True


def _is_safe_compileall_command(
    command: str, *, project_dir: Path | None = None
) -> bool:
    normalized = " ".join(str(command or "").strip().split())
    blocked_fragments = ("<", ">", "|", ";", "&", "$(", "`")
    if any(fragment in normalized for fragment in blocked_fragments):
        return False

    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return False

    if len(tokens) < 4 or tokens[:3] not in (
        ["python", "-m", "compileall"],
        ["python3", "-m", "compileall"],
    ):
        return False

    operands = tokens[3:]
    if not operands:
        return False
    if any(token.startswith("-") for token in operands):
        return False

    for operand in operands:
        path_text = str(operand or "").strip()
        if not path_text:
            return False
        candidate = Path(path_text)
        if (
            candidate.is_absolute()
            or ".." in candidate.parts
            or re.match(r"^[A-Za-z]:[\\/]", path_text)
            or path_text.startswith(("~", "\\\\", "//"))
        ):
            return False
        if project_dir is not None:
            try:
                resolved = project_dir / normalize_path_reference(
                    path_text, project_dir
                )
            except TaskWorkspaceViolationError:
                return False
            if resolved.is_dir():
                continue
            if resolved.is_file() and resolved.suffix == ".py":
                continue
            return False
        elif candidate.suffix != ".py":
            return False

    return True


def _open_read_path_is_safe(path_value: str, project_dir: Path | None) -> bool:
    raw = str(path_value or "").strip()
    if not raw:
        return False
    if raw.startswith(("~", "/", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", raw):
        return False
    if ".." in Path(raw).parts:
        return False
    if project_dir is None:
        return True
    try:
        normalize_path_reference(raw, project_dir)
    except TaskWorkspaceViolationError:
        return False
    return True


def _open_read_calls_are_safe(script: str, project_dir: Path | None) -> bool:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return False

    open_calls: list[ast.Call] = []
    read_open_calls: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                open_calls.append(node)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "read"
                and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name)
                and node.func.value.func.id == "open"
            ):
                read_open_calls.add(id(node.func.value))

    if not open_calls or len(read_open_calls) != len(open_calls):
        return False

    for open_call in open_calls:
        if id(open_call) not in read_open_calls:
            return False
        if not open_call.args or not isinstance(open_call.args[0], ast.Constant):
            return False
        path_value = open_call.args[0].value
        if not isinstance(path_value, str) or not _open_read_path_is_safe(
            path_value, project_dir
        ):
            return False

        mode_value = "r"
        if len(open_call.args) >= 2:
            if not isinstance(open_call.args[1], ast.Constant):
                return False
            mode_value = open_call.args[1].value
        for keyword in open_call.keywords:
            if keyword.arg == "mode":
                if not isinstance(keyword.value, ast.Constant):
                    return False
                mode_value = keyword.value.value
        if not isinstance(mode_value, str) or mode_value not in {"r", "rt"}:
            return False

    return True


def _python_inline_verification_script(
    command: str, *, project_dir: Path | None = None
) -> str | None:
    normalized = " ".join(str(command or "").strip().split())
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return None
    if len(tokens) != 3 or tokens[0] not in {"python", "python3"} or tokens[1] != "-c":
        return None

    script = tokens[2]
    lowered = script.lower()
    blocked_fragments = (
        "__",
        ".write(",
        ".unlink(",
        ".rename(",
        ".replace(",
        "remove(",
        "rmdir(",
        "mkdir(",
        "shutil",
        "subprocess",
        "socket",
        "requests",
        "urllib",
        "http://",
        "https://",
        "os.",
        "sys.argv",
        "eval(",
        "exec(",
    )
    if any(fragment in lowered for fragment in blocked_fragments):
        return None
    if _is_literal_sys_exit_script(script):
        return script
    path_check = "pathlib.path(" in lowered and any(
        fragment in lowered for fragment in (".read_text(", ".exists(")
    )
    open_read_check = "open(" in lowered and _open_read_calls_are_safe(
        script, project_dir
    )
    config_check = "configparser" in lowered and ".read(" in lowered
    if not (path_check or open_read_check or config_check):
        return None
    if not any(fragment in lowered for fragment in ("sys.exit(", "print(")):
        return None
    return script


def _is_literal_sys_exit_script(script: str) -> bool:
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return False

    body = list(tree.body)
    if body and isinstance(body[0], ast.Import):
        names = {alias.name for alias in body[0].names}
        if names != {"sys"}:
            return False
        body = body[1:]

    if len(body) != 1 or not isinstance(body[0], ast.Expr):
        return False
    call = body[0].value
    if not isinstance(call, ast.Call):
        return False
    if not (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "exit"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "sys"
    ):
        return False
    if len(call.args) != 1 or call.keywords:
        return False
    arg = call.args[0]
    return isinstance(arg, ast.Constant) and isinstance(arg.value, int)


def _patch_python_verification_cmd(command: str) -> str:
    """Prepend 'import sys; ' when a python -c script uses sys.* without importing it."""
    normalized = " ".join(str(command or "").strip().split())
    if not normalized.startswith(("python -c ", "python3 -c ")):
        return command
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return command
    if len(tokens) != 3:
        return command
    script = tokens[2]
    imports_sys = bool(re.search(r"(^|;)\s*import\s+[^;]*\bsys\b", script))
    if "sys." in script and not imports_sys:
        script = "import sys; " + script
        return f"{tokens[0]} -c {shlex.quote(script)}"
    return command


def _normalize_unittest_module_command(command: str, project_dir: Path) -> str:
    """Run unittest module references through discovery when tests/ is not a package."""
    normalized = " ".join(str(command or "").strip().split())
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return command

    if len(tokens) != 4 or tokens[:3] not in (
        ["python", "-m", "unittest"],
        ["python3", "-m", "unittest"],
    ):
        return command

    module_name = tokens[3]
    if module_name.startswith("-") or "/" in module_name or "\\" in module_name:
        return command

    path_parts = module_name.split(".")
    if len(path_parts) < 2:
        return command

    candidate = project_dir.joinpath(*path_parts).with_suffix(".py")
    try:
        candidate.relative_to(project_dir.resolve())
    except ValueError:
        return command

    tests_dir = project_dir / path_parts[0]
    if not candidate.is_file() or (tests_dir / "__init__.py").exists():
        return command

    pattern = candidate.name
    return (
        f"{tokens[0]} -m unittest discover "
        f"-s {shlex.quote(str(tests_dir.relative_to(project_dir)))} "
        f"-p {shlex.quote(pattern)}"
    )


def _node_eval_script(command: str) -> str | None:
    normalized = " ".join(str(command or "").strip().split())
    if not normalized.startswith("node -e "):
        return None
    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        tokens = []
    if len(tokens) != 3 or tokens[0] != "node" or tokens[1] != "-e":
        return None
    script = tokens[2]
    return script.replace('\\\\"', '"').replace('\\"', '"')


def _same_simple_verification_command(command: str, verification: str) -> bool:
    if command == verification:
        return True
    try:
        if shlex.split(command, posix=True) == shlex.split(verification, posix=True):
            return True
    except ValueError:
        pass
    command_script = _node_eval_script(command)
    verification_script = _node_eval_script(verification)
    return bool(command_script and command_script == verification_script)


def _admitted_local_shell_commands(
    project_dir: Path, commands: list[Any]
) -> list[str] | None:
    normalized_cmds = [
        str(c or "").strip() for c in (commands or []) if str(c or "").strip()
    ]
    if not normalized_cmds:
        return None
    if not all(_is_safe_local_shell_command(c) for c in normalized_cmds):
        return None
    for cmd in normalized_cmds:
        try:
            assert_no_workspace_cd_escape(cmd, project_dir)
        except TaskWorkspaceViolationError:
            return None
        if not _local_shell_command_paths_are_safe(cmd, project_dir):
            return None
    return normalized_cmds


def _simple_verification_command_to_run(
    project_dir: Path, commands: list[Any], verification_command: Any
) -> str | None:
    normalized_commands = [str(command or "").strip() for command in commands or []]
    verification = str(verification_command or "").strip()
    if len(normalized_commands) != 1:
        return None
    command = normalized_commands[0]
    command_is_simple_verification = _is_simple_verification_command(
        command, project_dir=project_dir
    )
    verification_is_simple = _is_simple_verification_command(
        verification, project_dir=project_dir
    )
    if not verification and _is_safe_compileall_command(
        command, project_dir=project_dir
    ):
        command_to_run = command
    elif not verification and command_is_simple_verification:
        command_to_run = command
    elif not verification:
        return None
    elif _same_simple_verification_command(command, verification):
        command_to_run = verification
    elif (
        command.startswith("node -e ")
        and verification.startswith("node -e ")
        and command_is_simple_verification
        and verification_is_simple
    ):
        command_to_run = command
    elif command_is_simple_verification and verification_is_simple:
        command_to_run = command
    else:
        return None
    command_to_run = _normalize_unittest_module_command(command_to_run, project_dir)
    command_to_run = _patch_python_verification_cmd(command_to_run)
    if not _is_simple_verification_command(command_to_run, project_dir=project_dir):
        return None
    return command_to_run


def local_verification_command_is_executable(
    *, project_dir: Path, verification_command: Any
) -> bool:
    """Whether Structured Runtime admits a standalone verification command."""

    command = str(verification_command or "").strip()
    return bool(command) and _is_simple_verification_command(
        command, project_dir=project_dir
    )


def local_step_commands_are_executable(
    *, project_dir: Path, commands: list[Any], verification_command: Any
) -> bool:
    """True when one of the Orchestrator's own local executors admits the step.

    Mirrors the admission order of the execution loop: read-only inspection,
    simple verification, then the safe local shell channel.  Nothing is run.
    """

    if commands and all(_is_read_only_inspection_command(str(c)) for c in commands):
        return True
    if (
        _simple_verification_command_to_run(project_dir, commands, verification_command)
        is not None
    ):
        return True
    return _admitted_local_shell_commands(project_dir, commands) is not None


def _execute_read_only_inspection_step(
    *,
    project_dir: Path,
    commands: list[Any],
    verification_command: Any = None,
    execution_topology: ExecutionTopology | None = None,
) -> dict[str, Any] | None:
    if not commands or not all(
        _is_read_only_inspection_command(str(c)) for c in commands
    ):
        return None
    meaningful_verification = _verification_is_meaningful(verification_command)

    outputs: list[str] = []
    for command in commands:
        result = execute_verification_command(
            project_dir=project_dir,
            command=str(command),
            timeout_seconds=settings.READ_ONLY_INSPECTION_TIMEOUT_SECONDS,
            include_evidence=True,
            execution_topology=execution_topology,
            check_structured_verification=False,
        )
        if not result.get("success"):
            try:
                executable = shlex.split(str(command), posix=True)[0]
            except (ValueError, IndexError):
                executable = ""
            if (
                executable in {"grep", "rg", "ripgrep"}
                and result.get("returncode") == 1
            ):
                outputs.append(f"$ {command}\n(no matches)")
                continue
            return {
                "status": "failed",
                "output": result.get("output", ""),
                "error": result.get("output", "read-only inspection command failed"),
                "files_changed": [],
                "verification_refusal": verification_refusal(result),
            }
        command_output = str(result.get("output") or "").strip()
        if command_output:
            outputs.append(f"$ {command}\n{command_output}")
    return {
        "status": "completed",
        "output": "\n\n".join(outputs),
        "verification_output": "",
        # Weak presence probes remain inspection metadata.  A meaningful
        # behavioral check stays on the existing assessment path, which
        # executes it and records its verification evidence after inspection.
        "skip_declared_verification": not meaningful_verification,
        "files_changed": [],
    }


def _execute_local_shell_commands_step(
    *,
    project_dir: Path,
    commands: list[Any],
    verification_command: Any,
    execution_topology: ExecutionTopology | None = None,
) -> dict[str, Any] | None:
    normalized_cmds = _admitted_local_shell_commands(project_dir, commands)
    if normalized_cmds is None:
        return None
    refuse_local_execution("local_shell_commands")

    files_before = set(
        os.path.relpath(os.path.join(root, f), project_dir)
        for root, _, files in os.walk(project_dir)
        for f in files
    )
    dirs_before = set(
        os.path.relpath(root, project_dir)
        for root, _, _ in os.walk(project_dir)
        if os.path.relpath(root, project_dir) != "."
    )
    outputs: list[str] = []
    for cmd in normalized_cmds:
        try:
            env = workspace_python_command_env(project_dir, cmd)
            result = subprocess.run(
                cmd,
                cwd=str(project_dir),
                shell=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {
                "status": "failed",
                "output": f"Command timed out: {cmd}",
                "error": "timeout",
                "files_changed": [],
            }
        if result.returncode != 0:
            err = "\n".join(
                filter(None, [result.stdout.strip(), result.stderr.strip()])
            )
            return {
                "status": "failed",
                "output": err,
                "error": err,
                "files_changed": [],
            }
        out = "\n".join(filter(None, [result.stdout.strip(), result.stderr.strip()]))
        if out:
            outputs.append(f"$ {cmd}\n{out}")

    files_after = set(
        os.path.relpath(os.path.join(root, f), project_dir)
        for root, _, files in os.walk(project_dir)
        for f in files
    )
    dirs_after = set(
        os.path.relpath(root, project_dir)
        for root, _, _ in os.walk(project_dir)
        if os.path.relpath(root, project_dir) != "."
    )
    files_changed = [
        f for f in files_after - files_before if not f.startswith(".agent")
    ]
    for relative_path in files_changed:
        try:
            ensure_shared_permissions(project_dir / relative_path)
        except Exception:
            pass
    for relative_path in dirs_after - dirs_before:
        if str(relative_path).startswith(".agent"):
            continue
        try:
            ensure_shared_permissions(project_dir / relative_path)
        except Exception:
            pass

    verification = _patch_python_verification_cmd(
        str(verification_command or "").strip()
    )
    if verification:
        vresult = execute_verification_command(
            project_dir=project_dir,
            command=verification,
            timeout_seconds=settings.SIMPLE_LOCAL_COMMAND_TIMEOUT_SECONDS,
            include_evidence=True,
            execution_topology=execution_topology,
            check_structured_verification=bool(verification),
        )
        if not vresult.get("success"):
            verr = vresult.get("output", "verification failed")
            return {
                "status": "failed",
                "output": verr,
                "error": verr,
                "files_changed": files_changed,
                "_verification_evidence": (
                    [vresult["verification_evidence"]]
                    if isinstance(vresult.get("verification_evidence"), dict)
                    else []
                ),
            }
        verification_evidence = vresult.get("verification_evidence")
    else:
        verification_evidence = None

    return {
        "status": "completed",
        "output": "\n\n".join(outputs),
        "verification_output": "",
        "files_changed": files_changed,
        "_verification_evidence": (
            [verification_evidence] if isinstance(verification_evidence, dict) else []
        ),
    }


def _execute_simple_verification_step(
    *,
    project_dir: Path,
    commands: list[Any],
    verification_command: Any,
    execution_topology: ExecutionTopology | None = None,
    sandbox_context: Any = None,
) -> dict[str, Any] | None:
    command_to_run = _simple_verification_command_to_run(
        project_dir, commands, verification_command
    )
    if command_to_run is None:
        return None

    result = execute_verification_command(
        project_dir=project_dir,
        command=command_to_run,
        timeout_seconds=settings.LOCAL_VERIFICATION_TIMEOUT_SECONDS,
        include_evidence=True,
        execution_topology=execution_topology,
        check_structured_verification=bool(str(verification_command or "").strip()),
        sandbox_context=sandbox_context,
    )
    declared = str(verification_command or "").strip()
    return {
        "status": "completed" if result.get("success") else "failed",
        "output": result.get("output", ""),
        "verification_output": result.get("output", ""),
        # The step's one command was its declared verification: it has run, and
        # nothing changes the workspace before the assessment.
        "skip_declared_verification": bool(declared)
        and len(commands or []) == 1
        and _same_simple_verification_command(str(commands[0]).strip(), declared),
        "error": "" if result.get("success") else result.get("output", ""),
        "files_changed": [],
        "_verification_evidence": (
            [result["verification_evidence"]]
            if isinstance(result.get("verification_evidence"), dict)
            else []
        ),
        "verification_refusal": verification_refusal(result),
    }
