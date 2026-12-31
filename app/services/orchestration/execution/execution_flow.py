"""Execution-flow decision helpers for orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.diagnostics.outcome_observability import (
    redact_observed_text,
)

from .python_resolution import ProjectPythonResolutionError, resolve_project_python
from .executor import ExecutorService
from .runtime import build_workspace_discovery_step, pre_run_baseline
from ..types import ValidationVerdict
from ..validation.workspace_guard import (
    TaskWorkspaceViolationError,
    assert_no_workspace_cd_escape,
)
from ..validation.integrity import python_test_files
from ..validation.validator import ValidatorService


@dataclass
class StepExecutionAssessment:
    step_status: str
    step_output: str
    error_message: str
    missing_files: List[str]
    stub_files: List[str]
    tool_failures: List[str]
    correction_hints: List[str]
    verification_output: str = ""
    validation_verdict: Optional[ValidationVerdict] = None
    # P44-CORE-01: set when the failing verification never started.
    verification_refusal: Optional[Dict[str, str]] = None


@dataclass
class ToolPathFailureDecision:
    action: str  # rewrite_step | manual_review | none
    message: str = ""
    rewritten_step: Optional[Dict[str, Any]] = None


def is_long_running_verification_task(
    execution_profile: str, step_description: str, task_prompt: str
) -> bool:
    combined = f"{execution_profile} {step_description} {task_prompt}".lower()
    verification_markers = (
        "verify",
        "verification",
        "refine",
        "integration",
        "end-to-end",
        "e2e",
        "test",
        "qa",
        "audit",
        "review",
        "build",
    )
    return execution_profile in {"test_only", "review_only"} or any(
        marker in combined for marker in verification_markers
    )


def determine_step_timeout(
    *,
    timeout_seconds: int,
    total_steps: int,
    execution_profile: str,
    step_description: str,
    task_prompt: str,
) -> int:
    if is_long_running_verification_task(
        execution_profile, step_description, task_prompt
    ):
        return max(600, min(timeout_seconds, 1800))
    return max(300, timeout_seconds // max(1, min(total_steps, 3)))


def _portable_relative_path(project_dir: Path, raw_path: str) -> Optional[Path]:
    path_text = str(raw_path or "").strip()
    if not path_text:
        return None
    candidate = Path(path_text)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        return None
    resolved = (project_dir / candidate).resolve()
    try:
        resolved.relative_to(project_dir.resolve())
    except ValueError:
        return None
    return resolved


def _execute_portable_posix_command(
    project_dir: Path, command: str
) -> Optional[Dict[str, Any]]:
    normalized = " ".join(str(command or "").strip().split())
    if not normalized:
        return None

    try:
        tokens = shlex.split(normalized, posix=True)
    except ValueError:
        return None

    if len(tokens) == 2 and tokens[0] == "cat":
        target = _portable_relative_path(project_dir, tokens[1])
        if target is None:
            return None
        if not target.is_file():
            return {
                "success": False,
                "command": command,
                "returncode": 1,
                "output": f"cat: {tokens[1]}: No such file",
            }
        return {
            "success": True,
            "command": command,
            "returncode": 0,
            "output": target.read_text(errors="replace")[:4000],
        }

    parts = [part.strip() for part in normalized.split("&&")]
    if not parts or not all(part for part in parts):
        return None

    outputs: List[str] = []
    for part in parts:
        try:
            part_tokens = shlex.split(part, posix=True)
        except ValueError:
            return None
        if len(part_tokens) == 3 and part_tokens[:2] == ["test", "-f"]:
            target = _portable_relative_path(project_dir, part_tokens[2])
            if target is None:
                return None
            if not target.is_file():
                return {
                    "success": False,
                    "command": command,
                    "returncode": 1,
                    "output": f"test: {part_tokens[2]}: file not found",
                }
            continue
        if len(part_tokens) >= 2 and part_tokens[0] == "echo":
            outputs.append(" ".join(part_tokens[1:]))
            continue
        return None

    return {
        "success": True,
        "command": command,
        "returncode": 0,
        "output": "\n".join(outputs),
    }


def _python_test_files_exist(project_dir: Path) -> bool:
    return bool(python_test_files(project_dir))


def _verification_success(
    *,
    project_dir: Path,
    raw_command: str,
    returncode: int,
    output: str,
) -> bool:
    if returncode != 0:
        return False
    normalized = " ".join(raw_command.strip().split())
    if "unittest" in normalized and "NO TESTS RAN" in output.upper():
        return not _python_test_files_exist(project_dir)
    return True


# Minimum non-trivial file size in bytes.  Files smaller than this are
# treated as "empty" (touch, echo '', placeholder stubs).
_MIN_MEANINGFUL_BYTES = 4
_GLOB_META_CHARS = {"*", "?", "["}


def _is_allowed_empty_sentinel_file(path: Path) -> bool:
    return path.name in {".gitkeep", "__init__.py"}


def _resolve_expected_path(
    project_dir: Path, raw_path: str
) -> Optional[tuple[Path, str]]:
    """
    Resolve one raw expected_files entry to (full_path, display_label).

    Handles both relative paths and absolute paths that include the project_dir
    prefix (which the planner sometimes emits). Returns None if the entry is blank.
    """
    path_text = str(raw_path or "").strip().strip("'\"\\")
    if not path_text:
        return None
    candidate = Path(path_text)
    if candidate.is_absolute():
        # Strip project_dir prefix if present so the path resolves correctly.
        try:
            rel = candidate.relative_to(project_dir)
            return project_dir / rel, str(rel)
        except ValueError:
            # Absolute path that is NOT under project_dir — use as-is.
            return candidate, path_text
    return project_dir / path_text, path_text


def _expand_expected_file_entry(
    project_dir: Path, raw_path: str
) -> tuple[list[tuple[Path, str]], str | None]:
    path_text = str(raw_path or "").strip().strip("'\"\\")
    if not path_text:
        return [], None
    if not any(char in path_text for char in _GLOB_META_CHARS):
        resolved = _resolve_expected_path(project_dir, path_text)
        return ([resolved] if resolved else []), path_text
    candidate = Path(path_text)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        resolved = _resolve_expected_path(project_dir, path_text)
        return ([resolved] if resolved else []), path_text
    matches: list[tuple[Path, str]] = []
    for match in sorted(project_dir.glob(path_text)):
        try:
            rel = match.resolve().relative_to(project_dir.resolve())
        except ValueError:
            continue
        if match.is_file():
            matches.append((match, rel.as_posix()))
    return matches, path_text


def missing_expected_files(project_dir: Path, expected_files: List[str]) -> List[str]:
    """Return expected paths that are truly absent (do not exist on disk at all)."""
    missing: List[str] = []
    for raw_path in expected_files or []:
        resolved_entries, label = _expand_expected_file_entry(project_dir, raw_path)
        if not label:
            continue
        if not resolved_entries:
            missing.append(label)
            continue
        if not any(full_path.exists() for full_path, _ in resolved_entries):
            missing.append(label)
        # Directories are not deliverable files — skip silently.
    return missing


def stub_expected_files(project_dir: Path, expected_files: List[str]) -> List[str]:
    """
    Return expected paths that exist on disk but are empty/stub (no real content).

    A file is a stub if it:
      - exists but is zero bytes, OR
      - exists but is smaller than _MIN_MEANINGFUL_BYTES AND contains only
        whitespace / comment lines (catches `# TODO` stubs).
    """
    stubs: List[str] = []
    for raw_path in expected_files or []:
        resolved_entries, _ = _expand_expected_file_entry(project_dir, raw_path)
        if not resolved_entries:
            continue
        for full_path, label in resolved_entries:
            if not full_path.exists() or full_path.is_dir():
                continue
            if _is_allowed_empty_sentinel_file(full_path):
                continue
            size = full_path.stat().st_size
            if size == 0:
                stubs.append(label)
                continue
            if size < _MIN_MEANINGFUL_BYTES:
                try:
                    content = full_path.read_text(errors="replace").strip()
                    if not content or all(
                        line.strip().startswith("#") or not line.strip()
                        for line in content.splitlines()
                    ):
                        stubs.append(label)
                except OSError:
                    pass
    return stubs


def _inject_project_venv_path(project_dir: Path, env: Dict[str, str]) -> Dict[str, str]:
    """Prepend .venv/bin (or venv/bin) to PATH when a project virtualenv exists.

    Without this, step verification commands like `pip show <pkg>` resolve to the
    orchestrator's pip, which cannot see packages installed in the project's venv.
    """
    for venv_bin in (project_dir / ".venv" / "bin", project_dir / "venv" / "bin"):
        if venv_bin.is_dir():
            env = dict(env)
            env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
            break
    return env


def _strip_orchestrator_pip_shadow(
    project_dir: Path, command: str, env: Dict[str, str]
) -> Dict[str, str]:
    """Drop the orchestrator's own interpreter dir from PATH for bare pip commands
    when the project has no virtualenv.

    Executing agents run with the plain system PATH; without a project venv they
    install via the system pip (e.g. `pip install -e . --break-system-packages`
    under PEP 668). The orchestrator's venv/bin — prepended to PATH for
    verification — carries its own pip, which shadows the system pip and cannot
    see those packages, so `pip show <pkg>` fails despite a successful install.
    Only applies to a single bare pip/pip3 invocation; compound shell commands
    and projects with a venv keep the existing PATH untouched.
    """
    tokens = command.split()
    if not tokens or tokens[0] not in {"pip", "pip3"}:
        return env
    if any(ch in command for ch in (";", "&", "|")):
        return env
    for venv_bin in (project_dir / ".venv" / "bin", project_dir / "venv" / "bin"):
        if venv_bin.is_dir():
            return env
    orchestrator_bin = os.path.normpath(str(Path(sys.executable).parent))
    entries = env.get("PATH", "").split(os.pathsep)
    stripped = [
        entry for entry in entries if os.path.normpath(entry) != orchestrator_bin
    ]
    if len(stripped) == len(entries):
        return env
    if not shutil.which(tokens[0], path=os.pathsep.join(stripped)):
        return env
    env = dict(env)
    env["PATH"] = os.pathsep.join(stripped)
    return env


def execute_verification_command(
    *,
    project_dir: Path,
    command: str,
    timeout_seconds: int | None = None,
    include_evidence: bool = False,
    execution_topology: ExecutionTopology | None = None,
    check_structured_verification: bool = True,
    sandbox_context: Any = None,
) -> Dict[str, Any]:
    def result_with_evidence(
        result: Dict[str, Any], evidence: Dict[str, Any]
    ) -> Dict[str, Any]:
        if include_evidence:
            result["verification_evidence"] = evidence
        return result

    if timeout_seconds is None:
        timeout_seconds = settings.LOCAL_VERIFICATION_TIMEOUT_SECONDS
    raw_command = str(command or "").strip()
    if not raw_command:
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=raw_command,
            command_execution_status="skipped",
            verification_status="unknown",
            process_exit_code=None,
            started_at=None,
            ended_at=None,
            duration_seconds=None,
            stdout_bytes=None,
            stderr_bytes=None,
            output_text="",
            execution_kind="not_started",
        )
        return result_with_evidence(
            {
                "success": True,
                "command": raw_command,
                "returncode": 0,
                "output": "",
            },
            evidence,
        )
    if check_structured_verification:
        try:
            resolved_topology = ExecutionTopology(
                execution_topology or ExecutionTopology.STRUCTURED_ORCHESTRATOR
            )
        except (TypeError, ValueError):
            resolved_topology = ExecutionTopology.STRUCTURED_ORCHESTRATOR
        if resolved_topology is ExecutionTopology.STRUCTURED_ORCHESTRATOR:
            from app.services.orchestration.phases.execution_local_steps import (
                local_verification_command_is_executable,
            )

            if not local_verification_command_is_executable(
                project_dir=project_dir,
                verification_command=raw_command,
            ):
                rejection = (
                    "Structured Runtime refused unsupported verification command"
                )
                evidence = _verification_evidence_record(
                    declared_command=raw_command,
                    executed_command=raw_command,
                    command_execution_status="rejected",
                    verification_status="failed",
                    process_exit_code=None,
                    started_at=None,
                    ended_at=None,
                    duration_seconds=None,
                    stdout_bytes=None,
                    stderr_bytes=None,
                    output_text=rejection,
                    execution_kind="not_started",
                    capture_error="structured_verification_capability_rejected",
                )
                return result_with_evidence(
                    {
                        "success": False,
                        "command": raw_command,
                        "returncode": 126,
                        "output": rejection,
                    },
                    evidence,
                )
    try:
        assert_no_workspace_cd_escape(raw_command, project_dir)
    except TaskWorkspaceViolationError as exc:
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=raw_command,
            command_execution_status="rejected",
            verification_status="failed",
            process_exit_code=None,
            started_at=None,
            ended_at=None,
            duration_seconds=None,
            stdout_bytes=None,
            stderr_bytes=None,
            output_text="",
            execution_kind="not_started",
            capture_error="workspace_boundary_rejected",
        )
        return result_with_evidence(
            {
                "success": False,
                "command": raw_command,
                "returncode": 2,
                "output": str(exc),
            },
            evidence,
        )

    from app.services.orchestration.execution.sandbox_gateway import (
        LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE,
        local_workspace_execution_admitted,
        sandbox_c2_mode_enabled,
    )

    if sandbox_c2_mode_enabled():
        # C2-B: never fall through to in-process or subprocess execution.
        result, evidence = _execute_verification_in_sandbox(
            raw_command, timeout_seconds, sandbox_context, project_dir=project_dir
        )
        return result_with_evidence(result, evidence)

    portable_started_at = datetime.now(UTC).isoformat()
    portable_started_monotonic = time.monotonic()
    portable_result = _execute_portable_posix_command(project_dir, raw_command)
    if portable_result is not None:
        portable_output = str(portable_result.get("output") or "")
        portable_bytes = portable_output.encode("utf-8", errors="replace")
        portable_ended_at = datetime.now(UTC).isoformat()
        portable_duration = max(0.0, time.monotonic() - portable_started_monotonic)
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=raw_command,
            command_execution_status="completed",
            verification_status=(
                "passed" if portable_result.get("success") else "failed"
            ),
            process_exit_code=None,
            started_at=portable_started_at,
            ended_at=portable_ended_at,
            duration_seconds=portable_duration,
            stdout_bytes=portable_bytes,
            stderr_bytes=b"",
            output_text=portable_output,
            execution_kind="in_process_portable",
        )
        return result_with_evidence(portable_result, evidence)

    # P46B-01: outside C2 there is no containment boundary for workspace code.
    # Only read-only inspection runs locally, with host tools and without the
    # workspace interpreter, virtualenv or PYTHONPATH; everything else is a
    # typed not-started refusal unless the explicit trusted grant is held.
    inspection_only = False
    if not local_workspace_execution_admitted():
        from app.services.orchestration.phases.execution_local_steps import (
            _is_read_only_inspection_command,
        )

        if not _is_read_only_inspection_command(raw_command):
            refusal_output = (
                "Local execution refused: generated-code containment is "
                f"unavailable for `{raw_command[:200]}`"
            )
            evidence = _verification_evidence_record(
                declared_command=raw_command,
                executed_command=raw_command,
                command_execution_status="rejected",
                verification_status="failed",
                process_exit_code=None,
                started_at=None,
                ended_at=None,
                duration_seconds=None,
                stdout_bytes=None,
                stderr_bytes=None,
                output_text=refusal_output,
                execution_kind="not_started",
                capture_error=LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE,
            )
            return result_with_evidence(
                {
                    "success": False,
                    "command": raw_command,
                    "returncode": 126,
                    "output": refusal_output,
                },
                evidence,
            )
        inspection_only = True

    python_rewrite = raw_command in {"python", "python3"} or raw_command.startswith(
        ("python ", "python3 ")
    )
    try:
        resolved_python = (
            None if inspection_only else resolve_project_python(project_dir)
        )
    except ProjectPythonResolutionError as exc:
        if python_rewrite:
            evidence = _verification_evidence_record(
                declared_command=raw_command,
                executed_command=raw_command,
                command_execution_status="rejected",
                verification_status="failed",
                process_exit_code=None,
                started_at=None,
                ended_at=None,
                duration_seconds=None,
                stdout_bytes=None,
                stderr_bytes=None,
                output_text="",
                execution_kind="not_started",
                capture_error="python_resolution_failed",
            )
            return result_with_evidence(
                {
                    "success": False,
                    "command": raw_command,
                    "returncode": 2,
                    "output": str(exc),
                },
                evidence,
            )
        # Non-Python commands never needed the interpreter; they keep running
        # without the interpreter PATH prefix.
        resolved_python = None
    command_to_run = raw_command
    if raw_command in {"python", "python3"}:
        command_to_run = subprocess.list2cmdline([resolved_python])
    elif raw_command.startswith("python "):
        command_to_run = (
            subprocess.list2cmdline([resolved_python]) + raw_command[len("python") :]
        )
    elif raw_command.startswith("python3 "):
        command_to_run = (
            subprocess.list2cmdline([resolved_python]) + raw_command[len("python3") :]
        )

    try:
        env = os.environ.copy()
        if resolved_python is not None:
            python_dir = str(Path(resolved_python).parent)
            env["PATH"] = python_dir + os.pathsep + env.get("PATH", "")
        if not inspection_only:
            env = workspace_python_command_env(project_dir, raw_command, base_env=env)
            env = _inject_project_venv_path(project_dir, env)
            env = _strip_orchestrator_pip_shadow(project_dir, raw_command, env)
        started_at = datetime.now(UTC).isoformat()
        started_monotonic = time.monotonic()
        completed = subprocess.run(
            command_to_run,
            cwd=str(project_dir),
            env=env,
            shell=True,
            capture_output=True,
            text=False,
            timeout=timeout_seconds,
        )
        ended_at = datetime.now(UTC).isoformat()
        duration_seconds = max(0.0, time.monotonic() - started_monotonic)
        stdout_bytes, stdout_text = _captured_process_stream(completed.stdout)
        stderr_bytes, stderr_text = _captured_process_stream(completed.stderr)
        output = "\n".join(
            part for part in [stdout_text.strip(), stderr_text.strip()] if part
        ).strip()
        if completed.returncode != 0 and not output:
            output = (
                "Verification command failed with return code "
                f"{completed.returncode}: {raw_command}"
            )
        success = _verification_success(
            project_dir=project_dir,
            raw_command=raw_command,
            returncode=completed.returncode,
            output=output,
        )
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=command_to_run,
            command_execution_status="completed",
            verification_status="passed" if success else "failed",
            process_exit_code=completed.returncode,
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=duration_seconds,
            stdout_bytes=stdout_bytes,
            stderr_bytes=stderr_bytes,
            output_text=output,
            execution_kind="subprocess",
        )
        from app.services.orchestration.phases.execution_local_steps import (
            _is_read_only_inspection_command,
        )

        return result_with_evidence(
            {
                "success": success,
                "command": raw_command,
                "returncode": completed.returncode,
                # Inspection output is file content, not a failure report.
                "output": (
                    output[:4000]
                    if _is_read_only_inspection_command(raw_command)
                    else project_verification_output(output)
                ),
            },
            evidence,
        )
    except subprocess.TimeoutExpired as exc:
        ended_at = datetime.now(UTC).isoformat()
        duration_seconds = (
            max(0.0, time.monotonic() - started_monotonic)
            if "started_monotonic" in locals()
            else None
        )
        try:
            timeout_stdout_bytes, timeout_stdout_text = _captured_process_stream(
                exc.stdout
            )
            timeout_stderr_bytes, timeout_stderr_text = _captured_process_stream(
                exc.stderr
            )
            capture_error = None
        except Exception:
            timeout_stdout_bytes = timeout_stderr_bytes = None
            timeout_stdout_text = timeout_stderr_text = ""
            capture_error = "timeout_output_decode_failed"
        timeout_output = "\n".join(
            part
            for part in [timeout_stdout_text.strip(), timeout_stderr_text.strip()]
            if part
        )
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=command_to_run,
            command_execution_status="timed_out",
            verification_status="failed",
            process_exit_code=None,
            started_at=started_at if "started_at" in locals() else None,
            ended_at=ended_at,
            duration_seconds=duration_seconds,
            stdout_bytes=timeout_stdout_bytes,
            stderr_bytes=timeout_stderr_bytes,
            output_text=timeout_output,
            execution_kind="subprocess",
            capture_error=capture_error,
        )
        return result_with_evidence(
            {
                "success": False,
                "command": raw_command,
                "returncode": None,
                "output": f"Verification command timed out after {timeout_seconds}s",
            },
            evidence,
        )


# P44-CORE-01: the reasons ``resolve_attempt_authority`` and the Gateway's
# post-result fence check return when this attempt no longer holds authority.
_ATTEMPT_AUTHORITY_REFUSALS = frozenset(
    {
        "task_execution_missing",
        "task_execution_binding_mismatch",
        "task_execution_cancelled",
        "task_execution_not_running",
        "dispatch_not_claimed",
        "session_generation_mismatch",
        "stale_attempt",
        "worker_ownership_mismatch",
        "session_not_running",
        "task_not_running",
    }
)
_INFRASTRUCTURE_REFUSALS = frozenset(
    {"host_unavailable", "sandbox_result_missing", "internal_error", "cancelled"}
)


def _verification_refusal_class(capture_error: str, reason: str) -> str:
    if (
        capture_error == "structured_verification_capability_rejected"
        or reason == "unsupported_operation"
    ):
        return "unsupported_operation"
    if capture_error == "workspace_boundary_rejected":
        return "workspace_boundary"
    if reason in _ATTEMPT_AUTHORITY_REFUSALS or reason.startswith("late_result:"):
        return "authority"
    if reason in _INFRASTRUCTURE_REFUSALS or reason.startswith(
        ("host_rejected:", "bridge_result_invalid:")
    ):
        return "infrastructure"
    # trusted_execution_context_missing, Bridge configuration and snapshot
    # admission reasons.
    return "runtime_admission"


def verification_refusal(result: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """The typed refusal of a verification without an accepted result.

    P44-CORE-01: read from the evidence record every refusal producer of
    ``execute_verification_command`` already writes, never from the output
    text. ``None`` for a command whose result was accepted, whatever its
    outcome. P46D-04: ``execution_kind`` is present only when the command ran
    and its result was discarded, or when whether it ran is unknown.
    """

    evidence = result.get("verification_evidence")
    if result.get("success") or not isinstance(evidence, dict):
        return None
    if evidence.get("command_execution_status") != "rejected":
        return None
    capture_error = str(evidence.get("capture_error") or "")
    reason = str(result.get("sandbox_rejection") or capture_error)
    execution_kind = str(evidence.get("execution_kind") or "")
    return {
        **(
            {"execution_kind": execution_kind}
            if execution_kind in {"host_sandbox", "unknown"}
            else {}
        ),
        "refusal_class": _verification_refusal_class(capture_error, reason),
        "reason": reason,
        "capture_error": capture_error,
        "command": str(result.get("command") or "")[:500],
    }


def _unsupported_environment_refusal(
    *,
    step: Dict[str, Any],
    step_result: Dict[str, Any],
    output: str,
    baseline: Optional[Dict[str, Any]],
) -> Optional[Dict[str, str]]:
    """A contained pytest run stopped by a module the Sandbox does not have.

    P47-PORTABILITY-02: no source edit can install it, so it takes the existing
    unsupported-operation terminal instead of Debug Repair.
    """

    from app.services.orchestration.diagnostics.debug_feedback import (
        pytest_stopped,
        unavailable_baseline_modules,
    )

    records = step_result.get("_verification_evidence")
    evidence = records[-1] if isinstance(records, list) and records else None
    if (
        baseline is None
        or not isinstance(evidence, dict)
        or evidence.get("execution_kind") != "host_sandbox"
        or (
            evidence.get("process_exit_code") not in {2, 4}
            and pytest_stopped(output) is None
        )
    ):
        return None
    modules = unavailable_baseline_modules(output, Path(baseline["snapshot_path"]))
    if not modules:
        return None
    return {
        "execution_kind": "unsupported_environment",
        "refusal_class": "unsupported_operation",
        "reason": "sandbox_module_unavailable:" + ",".join(modules),
        "capture_error": "",
        "command": str(step.get("verification") or "")[:500],
    }


def verification_environment_recovery_record(
    *,
    refusal: Optional[Dict[str, str]],
    evidence_records: Any,
    evidence_ref: Optional[str] = None,
    accepted_plan_identity: Optional[str] = None,
    accepted_path_authority_identity: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build a review-only recovery record from trustworthy contained evidence.

    This is intentionally narrower than ``verification_refusal``.  A generic
    unsupported-operation string is not enough: the command must have run in
    the contained host sandbox, completed with a pytest collection exit, and
    produced the hashes that bind the original obligation to the evidence.
    The returned record never grants source mutation or promotion authority.
    """

    if not isinstance(refusal, dict):
        return None
    if (
        refusal.get("execution_kind") != "unsupported_environment"
        or refusal.get("refusal_class") != "unsupported_operation"
        or not str(refusal.get("reason") or "").startswith(
            "sandbox_module_unavailable:"
        )
    ):
        return None
    records = evidence_records if isinstance(evidence_records, list) else []
    evidence = next(
        (
            item
            for item in reversed(records)
            if isinstance(item, dict) and item.get("execution_kind") == "host_sandbox"
        ),
        None,
    )
    if not isinstance(evidence, dict):
        return None
    declared_command = str(evidence.get("declared_command") or "")
    executed_command = str(evidence.get("command") or "")
    if (
        evidence.get("status") != "completed"
        or evidence.get("command_execution_status") != "completed"
        or evidence.get("verification_status") != "failed"
        or evidence.get("process_exit_code") not in {2, 4}
        or not declared_command
        or declared_command != str(refusal.get("command") or "")
        or executed_command != declared_command
        or not evidence.get("command_sha256")
        or not evidence.get("declared_command_sha256")
        or not evidence.get("output_sha256")
    ):
        return None

    return {
        "schema": "openclaw.verification_environment_recovery.v1",
        "status": "review_required",
        "reason": "verification_environment_review_required",
        "operator_action_required": True,
        "source_mutation_authorized": False,
        "promotion_authorized": False,
        "alternative_verification": None,
        "accepted_plan_identity": accepted_plan_identity,
        "accepted_path_authority_identity": accepted_path_authority_identity,
        "evidence_ref": evidence_ref,
        "refusal": dict(refusal),
        "original_verification": {
            "command": declared_command,
            "declared_command_sha256": evidence.get("declared_command_sha256"),
            "command_sha256": evidence.get("command_sha256"),
            "status": evidence.get("verification_status"),
            "execution_kind": evidence.get("execution_kind"),
            "process_exit_code": evidence.get("process_exit_code"),
            "output_sha256": evidence.get("output_sha256"),
            "evidence_ref": evidence_ref,
        },
    }


_MAX_VERIFICATION_OUTPUT_BYTES = 4096
_MAX_VERIFICATION_COMMAND_BYTES = 4096


def _captured_process_stream(value: Any) -> tuple[bytes, str]:
    if value is None:
        return b"", ""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace"), value
    raw = bytes(value)
    with io.TextIOWrapper(io.BytesIO(raw), newline=None) as stream:
        decoded = stream.read()
    return raw, decoded


def _execute_verification_in_sandbox(
    raw_command: str,
    timeout_seconds: int,
    sandbox_context: Any,
    *,
    project_dir: Path | None = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Route an admitted command through the C2 Gateway only.

    Admitted: the self-contained ``sys.exit`` script (C2-C2B) and, with the
    Task workspace, an admitted pytest command (P43-PRODUCT-23A).
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxAuthorityError,
        SandboxExecutionGateway,
        contained_output,
        sandbox_pytest_arguments,
        sandboxable_python_script,
    )

    def refused(
        reason: str,
        *,
        execution_kind: str = "not_started",
        started_at: Optional[str] = None,
        ended_at: Optional[str] = None,
        result: Any = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        # P46D-04: a discarded result stays rejected and its output unused, but
        # the record says whether the Sandbox process is known to have run.
        ran = execution_kind == "host_sandbox" and result is not None
        output = f"Sandbox gateway refused verification command: {reason}"
        evidence = _verification_evidence_record(
            declared_command=raw_command,
            executed_command=raw_command,
            command_execution_status="rejected",
            verification_status="failed",
            process_exit_code=result.exit_code if ran else None,
            started_at=started_at if ran else None,
            ended_at=ended_at if ran else None,
            duration_seconds=float(result.duration) if ran else None,
            stdout_bytes=None,
            stderr_bytes=None,
            output_text=output,
            execution_kind=execution_kind,
            capture_error="sandbox_gateway_rejected",
        )
        return (
            {
                "success": False,
                "command": raw_command,
                "returncode": 126,
                "output": output,
                "sandbox_rejection": reason,
            },
            evidence,
        )

    script = sandboxable_python_script(raw_command)
    pytest_args = (
        sandbox_pytest_arguments(raw_command, Path(project_dir))
        if script is None and project_dir is not None
        else None
    )
    if script is None and pytest_args is None:
        return refused("unsupported_operation")
    if sandbox_context is None:
        return refused("trusted_execution_context_missing")
    try:
        gateway = SandboxExecutionGateway.from_environment()
    except SandboxAuthorityError as exc:
        return refused(exc.reason)
    started_at = datetime.now(UTC).isoformat()
    if script is not None:
        outcome = gateway.execute_python(sandbox_context, script, timeout_seconds)
    else:
        outcome = gateway.execute_pytest(
            sandbox_context, pytest_args, Path(project_dir), timeout_seconds
        )
    ended_at = datetime.now(UTC).isoformat()
    if not outcome.accepted or outcome.result is None:
        return refused(
            outcome.reason or "sandbox_result_missing",
            execution_kind=outcome.execution_kind,
            started_at=started_at,
            ended_at=ended_at,
            result=outcome.result,
        )
    result = outcome.result
    if result.execution_status not in {"SUCCESS", "EXECUTION_FAILED", "TIMEOUT"}:
        # As in candidate validation: the Sandbox itself failed, so its output
        # says nothing about the candidate.
        return refused(
            result.execution_status.lower(), execution_kind=outcome.execution_kind
        )
    output = contained_output(result)
    success = result.execution_status == "SUCCESS" and result.exit_code == 0
    returncode = result.exit_code if result.exit_code is not None else 125
    if not success and not output:
        output = (
            f"Sandbox verification {result.execution_status.lower()} "
            f"(exit {result.exit_code}): {raw_command}"
        )
    if result.execution_status == "TIMEOUT":
        output = f"Verification timed out after {result.duration:.0f}s.\n{output}"
    evidence = contained_verification_evidence(
        raw_command, result, started_at=started_at, ended_at=ended_at, output=output
    )
    if pytest_args is not None and result.execution_status == "TIMEOUT":
        output = _with_other_failures(
            sandbox_context, Path(project_dir), pytest_args, output, evidence
        )
    if pytest_args is not None and result.exit_code == 1:
        success, output = _judge_against_original_project(
            sandbox_context, Path(project_dir), pytest_args, output, evidence
        )
    return (
        {
            "success": success,
            "command": raw_command,
            "returncode": returncode,
            "output": project_verification_output(output),
            "sandbox_request_id": result.request_id,
        },
        evidence,
    )


def _with_other_failures(
    context: Any,
    project_dir: Path,
    pytest_args: List[str],
    output: str,
    evidence: Dict[str, Any],
) -> str:
    from app.services.orchestration.execution.baseline_comparison import (
        failures_beside_hanging_test,
    )
    from app.services.orchestration.execution.sandbox_gateway import SandboxLateResult

    try:
        beside = failures_beside_hanging_test(
            context, project_dir=project_dir, pytest_args=pytest_args, output=output
        )
    except SandboxLateResult:
        return output
    if beside is None:
        return output
    evidence["repair_progress"] = beside[1].to_dict()
    return beside[0]


def _judge_against_original_project(
    context: Any,
    project_dir: Path,
    pytest_args: List[str],
    output: str,
    evidence: Dict[str, Any],
) -> tuple[bool, str]:
    """Whether the attempt may go on after failed tests, and what to report.

    Passing this way is not a passed check: the evidence keeps the exit code
    and the comparison, and Completion holds the change for review.
    """

    from app.services.orchestration.execution.baseline_comparison import (
        added_tests_failing_alike,
        compare_with_original_project,
        describe_established,
        failures_to_repair,
    )
    from app.services.orchestration.execution.sandbox_gateway import SandboxLateResult

    try:
        comparison = compare_with_original_project(
            context, project_dir=project_dir, pytest_args=pytest_args, output=output
        )
        if comparison is None:
            return False, output
        evidence["baseline_comparison"] = comparison.to_dict()
        if comparison.may_continue:
            unsteady = bool(comparison.unsteady)
            evidence["verification_status"] = (
                "inconsistent" if unsteady else "no_new_failures"
            )
            return True, (
                "Inconsistent test results. "
                if unsteady
                else "No new failures compared with the original project. "
            ) + describe_established(comparison)
        focused = failures_to_repair(context, comparison, project_dir=project_dir)
        evidence["baseline_comparison"]["added_failing_alike"] = (
            added_tests_failing_alike(
                context,
                project_dir=project_dir,
                pytest_args=pytest_args,
                output=output,
            )
        )
    except SandboxLateResult:
        # The attempt lost its authority; its caller finds that out itself.
        return False, output
    if focused:
        evidence["repair_progress"] = _measured_progress(focused)
    return False, focused or output


def _measured_progress(output: str) -> Optional[Dict[str, Any]]:
    from app.services.orchestration.diagnostics.debug_feedback import repair_progress

    progress = repair_progress(output)
    return progress.to_dict() if progress else None


def contained_verification_evidence(
    command: str, result: Any, *, started_at: str, ended_at: str, output: str
) -> Dict[str, Any]:
    """The evidence record of one finished Sandbox run, whoever asked for it."""

    success = result.execution_status == "SUCCESS" and result.exit_code == 0
    return _verification_evidence_record(
        declared_command=command,
        executed_command=command,
        command_execution_status=(
            "timed_out" if result.execution_status == "TIMEOUT" else "completed"
        ),
        verification_status="passed" if success else "failed",
        process_exit_code=result.exit_code,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=float(result.duration),
        stdout_bytes=result.stdout.encode("utf-8"),
        stderr_bytes=result.stderr.encode("utf-8"),
        output_text=output,
        execution_kind="host_sandbox",
    )


VERIFICATION_OUTPUT_MAX_CHARS = 4000
_VERIFICATION_OUTPUT_HEAD_CHARS = 1200
_PROJECTED_LINE_MAX_CHARS = 300
_OMISSION_MARKER_COST = 32
_PYTEST_RECORD_LINE = re.compile(r"^_{3,} .*[A-Za-z0-9].* _{3,}$")
_INFORMATIVE_OUTPUT_LINES = (
    # pytest sections and totals
    re.compile(r"^=+ .+ =+$|^=* ?(?:\d+ [a-z]+(?:, )?)+ in [\d.]+s\b"),
    # failure records and their exception text
    re.compile(r"^_{3,} .*[A-Za-z0-9].* _{3,}$|^E\s+\S"),
    # failure locations, exception lines and short-summary lines
    re.compile(
        r"^\S[^\s:]*\.py:\d+:|^\s*File \".+\", line \d+|^Traceback \(most recent"
        r"|^\s*[\w.]*(?:Error|Exception)\b(?::|$)|^(?:FAILED|ERROR) \S"
    ),
    # failing statement
    re.compile(r"^>"),
)


def project_verification_output(
    output: str, limit: int = VERIFICATION_OUTPUT_MAX_CHARS
) -> str:
    """Bounded verification output for every consumer of a command result.

    Output within ``limit`` is returned unchanged.  Longer output keeps its
    first ``_VERIFICATION_OUTPUT_HEAD_CHARS`` characters verbatim (so the
    existing head-based excerpts and failure classification see the same
    text), then spends the rest of the same budget on pytest structure,
    exception, location and failing-statement lines in output order, instead
    of echoed source.  A line inside a pytest failure record is kept only with
    its record header, so it is never attributed to another failure.  Every
    omission is marked, and a closing line states what was projected.
    Nothing is added except those markers.
    """

    text = str(output or "")
    if len(text) <= limit:
        return text
    head_end = text.find("\n", _VERIFICATION_OUTPUT_HEAD_CHARS)
    if head_end == -1 or head_end - _VERIFICATION_OUTPUT_HEAD_CHARS > 200:
        head_end = _VERIFICATION_OUTPUT_HEAD_CHARS
    head = text[:head_end]
    lines = text[head_end:].removeprefix("\n").splitlines()
    footer_reserve = 160
    budget = limit - len(head) - footer_reserve - _OMISSION_MARKER_COST
    ranked: list[tuple[int, int]] = []
    record: dict[int, int] = {}
    current_record: Optional[int] = None
    for index, line in enumerate(lines):
        if _PYTEST_RECORD_LINE.match(line):
            current_record = index
        elif line.startswith("="):
            current_record = None
        elif current_record is not None:
            record[index] = current_record
        for priority, pattern in enumerate(_INFORMATIVE_OUTPUT_LINES):
            if pattern.search(line):
                ranked.append((priority, index))
                break
    chosen: dict[int, str] = {}
    for _priority, index in sorted(ranked):
        if index in record and record[index] not in chosen:
            continue
        line = lines[index]
        if len(line) > _PROJECTED_LINE_MAX_CHARS:
            line = line[:_PROJECTED_LINE_MAX_CHARS] + " [line cut]"
        cost = len(line) + 1 + _OMISSION_MARKER_COST
        if cost <= budget:
            budget -= cost
            chosen[index] = line
    rendered = [head]
    previous = -1
    for index in sorted(chosen):
        if index - previous > 1:
            rendered.append(f"[... {index - previous - 1} lines omitted ...]")
        rendered.append(chosen[index])
        previous = index
    if len(lines) - previous > 1:
        rendered.append(f"[... {len(lines) - previous - 1} lines omitted ...]")
    rendered.append(
        f"[verification output projected: first {len(head)} characters verbatim, "
        f"then {len(chosen)} of {len(lines)} later lines; {len(text)} characters "
        "in the captured output]"
    )
    return "\n".join(rendered)


def _verification_evidence_record(
    *,
    declared_command: str,
    executed_command: str,
    command_execution_status: str,
    verification_status: str,
    process_exit_code: Optional[int],
    started_at: Optional[str],
    ended_at: Optional[str],
    duration_seconds: Optional[float],
    stdout_bytes: Optional[bytes],
    stderr_bytes: Optional[bytes],
    output_text: str,
    execution_kind: str,
    capture_error: Optional[str] = None,
) -> Dict[str, Any]:
    raw_command = str(executed_command or "")
    declared_text = str(declared_command or "")
    command_digest = hashlib.sha256(
        raw_command.encode("utf-8", errors="replace")
    ).hexdigest()
    declared_command_digest = hashlib.sha256(
        declared_text.encode("utf-8", errors="replace")
    ).hexdigest()
    try:
        safe_command = redact_observed_text(raw_command)
        safe_declared_command = redact_observed_text(declared_text)
        command_redaction_error = None
    except Exception:
        safe_command = safe_declared_command = ""
        command_redaction_error = "command_redaction_failed"
    command_redacted = safe_command != raw_command
    declared_command_redacted = safe_declared_command != declared_text
    command_bytes = safe_command.encode("utf-8", errors="replace")
    declared_bytes = safe_declared_command.encode("utf-8", errors="replace")
    command_truncated = len(command_bytes) > _MAX_VERIFICATION_COMMAND_BYTES
    declared_truncated = len(declared_bytes) > _MAX_VERIFICATION_COMMAND_BYTES
    safe_command = command_bytes[:_MAX_VERIFICATION_COMMAND_BYTES].decode(
        "utf-8", errors="ignore"
    )
    safe_declared_command = declared_bytes[:_MAX_VERIFICATION_COMMAND_BYTES].decode(
        "utf-8", errors="ignore"
    )

    output_bytes = (
        None
        if stdout_bytes is None or stderr_bytes is None
        else stdout_bytes + stderr_bytes
    )
    safe_output: Optional[str]
    output_truncated = False
    if capture_error:
        safe_output = None
    else:
        try:
            # Only the portion that could be retained is inspected and redacted.
            redaction_sample = str(output_text or "")[
                : _MAX_VERIFICATION_OUTPUT_BYTES + 8192
            ]
            redacted_output = redact_observed_text(redaction_sample)
            redacted_bytes = redacted_output.encode("utf-8", errors="replace")
            output_truncated = (
                output_bytes is not None
                and len(output_bytes) > _MAX_VERIFICATION_OUTPUT_BYTES
            ) or len(redacted_bytes) > _MAX_VERIFICATION_OUTPUT_BYTES
            safe_output = redacted_bytes[:_MAX_VERIFICATION_OUTPUT_BYTES].decode(
                "utf-8", errors="ignore"
            )
        except Exception:
            safe_output = None
            capture_error = "output_redaction_failed"

    record: Dict[str, Any] = {
        "declared_command": safe_declared_command,
        "declared_command_sha256": declared_command_digest,
        "declared_command_redacted": declared_command_redacted,
        "declared_command_truncated": declared_truncated,
        "command": safe_command,
        "command_sha256": command_digest,
        "command_redacted": command_redacted,
        "command_truncated": command_truncated,
        "execution_kind": execution_kind,
        "status": command_execution_status,
        "command_execution_status": command_execution_status,
        "verification_status": verification_status,
        "process_exit_code": process_exit_code,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "stdout_byte_count": None if stdout_bytes is None else len(stdout_bytes),
        "stderr_byte_count": None if stderr_bytes is None else len(stderr_bytes),
        "stdout_sha256": (
            None if stdout_bytes is None else hashlib.sha256(stdout_bytes).hexdigest()
        ),
        "stderr_sha256": (
            None if stderr_bytes is None else hashlib.sha256(stderr_bytes).hexdigest()
        ),
        "output_byte_count": None if output_bytes is None else len(output_bytes),
        "output_sha256": (
            None if output_bytes is None else hashlib.sha256(output_bytes).hexdigest()
        ),
        "output_stream_order": "stdout_then_stderr",
        "bounded_output": safe_output,
        "output_truncated": output_truncated,
        "capture_error": capture_error or command_redaction_error,
    }
    if verification_status == "failed":
        # Measured here, on the complete output, and read by every later decision.
        record["repair_progress"] = _measured_progress(output_text)
    return record


def workspace_python_command_env(
    project_dir: Path,
    command: str,
    *,
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    env = dict(base_env or os.environ)
    if not _is_inline_python_command(command):
        return env
    pythonpath_entries = _python_src_layout_pythonpath_entries(project_dir)
    if not pythonpath_entries:
        return env
    existing = env.get("PYTHONPATH", "")
    if existing:
        pythonpath_entries.extend(
            entry for entry in existing.split(os.pathsep) if entry
        )
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    return env


def _is_inline_python_command(command: str) -> bool:
    try:
        tokens = shlex.split(str(command or "").strip(), posix=True)
    except ValueError:
        return False
    if len(tokens) < 3:
        return False
    executable = Path(tokens[0]).name
    return executable.startswith("python") and "-c" in tokens[1:]


def _python_src_layout_pythonpath_entries(project_dir: Path) -> List[str]:
    root = project_dir.resolve()
    src_dir = root / "src"
    if not _has_python_src_layout(root):
        return []
    return [str(src_dir), str(root)]


def _has_python_src_layout(project_dir: Path) -> bool:
    src_dir = project_dir / "src"
    if not src_dir.is_dir():
        return False
    for config_name in ("pyproject.toml", "setup.cfg", "setup.py"):
        config_path = project_dir / config_name
        try:
            config_text = config_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            config_text = config_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            config_text = ""
        lowered = config_text.lower()
        if any(
            marker in lowered
            for marker in (
                'where = ["src"]',
                "where = ['src']",
                "package_dir",
                'pythonpath = ["src"]',
                "pythonpath = ['src']",
            )
        ):
            return True
    try:
        return any(
            candidate.is_dir() and (candidate / "__init__.py").exists()
            for candidate in src_dir.iterdir()
        )
    except OSError:
        return False


def patch_python_verification_imports(command: str) -> str:
    """Patch common model-generated python -c verification import omissions."""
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
    needs_sys = "sys." in script and not imports_sys
    stdlib_imports = {
        "json",
        "os",
        "pathlib",
        "re",
        "shlex",
        "subprocess",
        "sys",
        "typing",
        "unittest",
    }
    imported_modules: set[str] = set()
    for match in re.finditer(r"(^|;)\s*import\s+([^;]+)", script):
        for raw_name in match.group(2).split(","):
            name = raw_name.strip().split()[0].split(".")[0]
            if name:
                imported_modules.add(name)
    for match in re.finditer(r"(^|;)\s*from\s+([A-Za-z_][A-Za-z0-9_]*)\b", script):
        imported_modules.add(match.group(2))
    may_import_project_module = bool(imported_modules - stdlib_imports)
    if needs_sys or may_import_project_module:
        prefix = ""
        if needs_sys or may_import_project_module:
            prefix += "import sys; "
        script = prefix + script
        return f"{tokens[0]} -c {shlex.quote(script)}"
    return command


def assess_step_execution(
    *,
    db: Session,
    session_id: int,
    task_id: int,
    project_dir: Path,
    step: Dict[str, Any],
    step_result: Dict[str, Any],
    step_started_at: datetime,
    validation_profile: str,
    validation_severity: str = "standard",
    relaxed_mode: bool = False,
    execution_topology: ExecutionTopology | None = None,
    sandbox_context: Any = None,
    task_execution_id: Optional[int] = None,
) -> StepExecutionAssessment:
    step_output = str(step_result.get("output", ""))
    raw_status = str(step_result.get("status") or "").strip().lower()
    step_status = (
        "success"
        if raw_status in {"completed", "complete", "success", "succeeded", "done"}
        else "failed"
    )
    error_message = str(step_result.get("error", ""))
    refusal = (
        step_result.get("verification_refusal") if step_status == "failed" else None
    )
    missing_files: List[str] = []
    tool_failures: List[str] = []
    correction_hints: List[str] = []
    validation_verdict: Optional[ValidationVerdict] = None
    verification_output = str(step_result.get("verification_output", "") or "")

    expected_files = step.get("expected_files", []) or []
    if step_result.get(
        "skip_declared_verification"
    ) and ValidatorService._step_is_readonly_inspection(step):
        expected_files = []
    stub_files: List[str] = []

    if step_status == "success":
        missing_files = missing_expected_files(project_dir, expected_files)
        stub_files = stub_expected_files(project_dir, expected_files)
        if missing_files:
            step_status = "failed"
            missing_summary = ", ".join(missing_files[:6])
            error_message = (
                "Step reported success but expected files are missing: "
                f"{missing_summary}"
            )
            if stub_files:
                stub_summary = ", ".join(stub_files[:6])
                error_message += (
                    f". Note: these files EXIST but are empty/stub and need content: "
                    f"{stub_summary}. Write actual content, do not just recreate paths."
                )
        elif stub_files:
            # Files exist on disk but have no real content — distinct from missing.
            step_status = "failed"
            stub_summary = ", ".join(stub_files[:6])
            correction_hints = ExecutorService.stub_file_repair_hints(
                project_dir,
                stub_files,
                str(step.get("verification") or ""),
            )
            error_message = (
                "Step produced empty or stub files that contain no real content: "
                f"{stub_summary}. "
                "The files EXIST on disk — write their bodies, do not recreate paths."
            )
            if correction_hints:
                error_message += " | Retry hints: " + " | ".join(correction_hints[:3])

    structured_ops_present = isinstance(step.get("ops"), list) and any(
        isinstance(operation, dict)
        and str(operation.get("op") or "").strip()
        in {"write_file", "append_file", "replace_in_file"}
        for operation in step.get("ops", []) or []
    )
    commands_present = any(
        str(command or "").strip() for command in step.get("commands", []) or []
    )
    tool_failures = []
    if not (structured_ops_present and not commands_present):
        tool_failures = ExecutorService.recent_step_tool_failures(
            db,
            session_id,
            task_id,
            step_started_at,
        )
    if step_status == "success" and tool_failures:
        step_status = "failed"
        failure_summary = " | ".join(tool_failures[:3])
        correction_hints = ExecutorService.tool_failure_correction_hints(
            tool_failures, project_dir
        )
        error_message = (
            "Step reported success but task logs contain tool failures: "
            f"{failure_summary}"
        )
        if correction_hints:
            error_message += " | Retry hints: " + " | ".join(correction_hints[:3])

    verification_command = str(step.get("verification") or "").strip()
    if (
        step_status == "success"
        and verification_command
        and not step_result.get("skip_declared_verification")
    ):
        verification_command = patch_python_verification_imports(verification_command)
        verification_result = execute_verification_command(
            project_dir=project_dir,
            command=verification_command,
            include_evidence=True,
            execution_topology=execution_topology,
            # C2: the declared verification is the same contained route as
            # the step command; without the trusted context it fails closed.
            sandbox_context=sandbox_context,
        )
        verification_output = verification_result.get("output", "")
        step_result["verification_output"] = verification_output
        evidence_records = step_result.get("_verification_evidence") or []
        if isinstance(evidence_records, dict):
            evidence_records = [evidence_records]
        elif not isinstance(evidence_records, list):
            evidence_records = []
        observed_evidence = verification_result.get("verification_evidence")
        if isinstance(observed_evidence, dict):
            evidence_records.append(observed_evidence)
        step_result["_verification_evidence"] = evidence_records
        if not verification_result.get("success", False):
            step_status = "failed"
            error_message = (
                "Step verification command failed"
                f" (`{verification_command}`): {verification_output[:500]}"
            )
            refusal = verification_refusal(verification_result)

    if step_status == "success":
        validation_verdict = ValidatorService.validate_step_success(
            project_dir=project_dir,
            step=step,
            step_output=step_output,
            missing_expected_files=missing_files,
            tool_failures=tool_failures,
            validation_profile=validation_profile,
            reported_changed_files=step_result.get("files_changed", []),
            validation_severity=validation_severity,
            relaxed_mode=relaxed_mode,
            change_set=pre_run_baseline(project_dir, task_id, task_execution_id),
        )
        if not validation_verdict.accepted:
            step_status = "failed"
            error_message = "Step failed implementation validation: " + " | ".join(
                validation_verdict.reasons[:3]
            )

    if step_status == "failed" and refusal is None:
        refusal = _unsupported_environment_refusal(
            step=step,
            step_result=step_result,
            output=verification_output or step_output,
            baseline=pre_run_baseline(project_dir, task_id, task_execution_id),
        )

    return StepExecutionAssessment(
        step_status=step_status,
        step_output=step_output,
        error_message=error_message,
        missing_files=missing_files,
        stub_files=stub_files,
        tool_failures=tool_failures,
        correction_hints=correction_hints,
        verification_output=verification_output,
        validation_verdict=validation_verdict,
        verification_refusal=refusal if step_status == "failed" else None,
    )


def repeated_tool_path_failure_decision(
    *,
    step_index: int,
    execution_profile: str,
    validation_profile: str,
    expected_files: List[str],
    step: Dict[str, Any],
    project_dir: Path,
    error_message: str,
    relaxed_mode: bool = False,
) -> ToolPathFailureDecision:
    read_only_step = (
        execution_profile in {"review_only", "test_only"}
        or validation_profile != "implementation"
        or not expected_files
    )
    if read_only_step:
        return ToolPathFailureDecision(
            action="rewrite_step",
            message=(
                f"Step {step_index + 1} hit repeated workspace/tool-path failures, "
                "so the step was rewritten into a workspace-discovery inspection step "
                "instead of forcing manual review"
            ),
            rewritten_step=build_workspace_discovery_step(
                step, project_dir, error_message
            ),
        )
    if relaxed_mode:
        return ToolPathFailureDecision(
            action="rewrite_step",
            message=(
                f"Step {step_index + 1} hit repeated workspace/tool-path failures, "
                "so relaxed mode rewrote it into a workspace-discovery step before giving up"
            ),
            rewritten_step=build_workspace_discovery_step(
                step, project_dir, error_message
            ),
        )
    return ToolPathFailureDecision(
        action="manual_review",
        message=(
            f"Step {step_index + 1} hit repeated workspace/tool-path failures. "
            "Manual review is required before execution can continue."
        ),
    )
