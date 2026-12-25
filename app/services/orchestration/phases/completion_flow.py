"""Task completion and finalization flow."""

import asyncio
import difflib
import hashlib
import inspect
import json
import re
import uuid
from pathlib import Path
from datetime import UTC, datetime
from typing import Any, Dict, Optional

from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.policy import (
    COMPLETION_REPAIR_TIMEOUT_SECONDS,
)
from app.services.workspace.permissions import ensure_shared_permissions
from app.services.workspace.control_state_paths import control_state_of

__all__ = [
    "_run_evaluator",
]


_VISIBLE_TEXT_KEYS = {
    "finalAssistantVisibleText",
    "final_assistant_visible_text",
    "text",
    "output_text",
    "content_text",
}


def _resolve_template_review_policy(task: Any) -> Optional[dict]:
    template_id = getattr(task, "template_id", None)
    if not template_id:
        return None

    def _unresolved_template_policy() -> dict:
        """Keep a persisted review requirement from falling back to auto-publish."""

        return {
            "auto_promote_if": [],
            "hold_if": ["always"],
            "allowed_ops": [],
            "auto_promote_eligible": False,
        }

    try:
        from app.services.orchestration.workflow_templates import get_template

        tmpl = get_template(template_id)
        if not tmpl:
            return _unresolved_template_policy()
        policy = dict(tmpl.review_policy)
        policy["auto_promote_eligible"] = tmpl.auto_promote_eligible
        policy["allowed_ops"] = tmpl.allowed_ops
        return policy
    except Exception:
        return _unresolved_template_policy()


_EVALUATOR_PASS_LINE = re.compile(
    r"^[\s*_#>-]*VERDICT[\s*_]*:[\s*_]*PASS[\s*_.]*$", re.IGNORECASE | re.MULTILINE
)
_EVALUATOR_VERDICT_LINE = re.compile(
    r"^[\s*_#>-]*VERDICT[\s*_]*:", re.IGNORECASE | re.MULTILINE
)


def _evaluator_pass_stated(output: str) -> bool:
    """P50-CORE-15: PASS only from the final answer, never from reasoning.

    Text up to the last ``</think>`` and from an unclosed ``<think>`` on is
    reasoning, whether or not the provider honored thinking-off.  The answer
    must hold exactly one standalone verdict line, and it must be PASS.
    """

    answer = output or ""
    close = answer.lower().rfind("</think>")
    if close >= 0:
        answer = answer[close + len("</think>") :]
    opened = answer.lower().find("<think>")
    if opened >= 0:
        answer = answer[:opened]
    return len(_EVALUATOR_VERDICT_LINE.findall(answer)) == 1 and bool(
        _EVALUATOR_PASS_LINE.search(answer)
    )


_EVALUATOR_DIFF_MAX_FILES = 12
_EVALUATOR_DIFF_MAX_FILE_BYTES = 16_000
_EVALUATOR_DIFF_MAX_CHARS = 12_000
_EVALUATOR_VERIFICATION_MAX_CHARS = 1_200


def _evaluator_file_path(root: Any, relative_path: str) -> Optional[Path]:
    """Resolve one Candidate evidence path without granting filesystem authority."""

    if not root or not relative_path:
        return None
    root_path = Path(str(root)).resolve()
    candidate = (root_path / str(relative_path)).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError:
        return None
    return candidate


def _read_evaluator_file(
    root: Any, relative_path: str
) -> tuple[bool, Optional[str], Optional[str], bool]:
    """Read bounded text and the full hash of one canonical evidence file."""

    path = _evaluator_file_path(root, relative_path)
    if path is None or not path.is_file():
        return False, None, None, False
    try:
        raw = path.read_bytes()
    except OSError:
        return False, None, None, False
    digest = hashlib.sha256(raw).hexdigest()
    truncated = len(raw) > _EVALUATOR_DIFF_MAX_FILE_BYTES
    bounded = raw[:_EVALUATOR_DIFF_MAX_FILE_BYTES]
    return True, bounded.decode("utf-8", errors="replace"), digest, truncated


def _build_evaluator_candidate_evidence(
    candidate_evidence: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Project the persisted ChangeSet artifact into bounded factual evidence."""

    payload = candidate_evidence or {}
    change_set = payload.get("change_set") if isinstance(payload, dict) else None
    if not isinstance(change_set, dict):
        return {
            "authority": "persisted_task_execution_change_set_artifact",
            "status": "unavailable",
            "reason": "candidate_change_set_not_supplied",
        }

    artifact_path = change_set.get("artifact_path")
    snapshot_path = change_set.get("snapshot_path")
    paths = list(
        dict.fromkeys(
            str(path)
            for key in ("added_files", "modified_files", "deleted_files")
            for path in (change_set.get(key) or [])
            if str(path).strip()
        )
    )
    files: list[Dict[str, Any]] = []
    diff_parts: list[str] = []
    diff_chars = 0
    truncated = False
    incomplete = False
    for relative_path in paths[:_EVALUATOR_DIFF_MAX_FILES]:
        before_present, before_text, before_hash, before_truncated = (
            _read_evaluator_file(snapshot_path, relative_path)
        )
        candidate_present, candidate_text, candidate_hash, candidate_truncated = (
            _read_evaluator_file(artifact_path, relative_path)
        )
        before_lines = (
            before_text.splitlines(keepends=True) if before_present else ["<missing>\n"]
        )
        candidate_lines = (
            candidate_text.splitlines(keepends=True)
            if candidate_present
            else ["<missing>\n"]
        )
        diff = "".join(
            difflib.unified_diff(
                before_lines,
                candidate_lines,
                fromfile=f"BASELINE/{relative_path}",
                tofile=f"CANDIDATE/{relative_path}",
                lineterm="\n",
            )
        )
        remaining = _EVALUATOR_DIFF_MAX_CHARS - diff_chars
        if len(diff) > remaining:
            truncated = True
        if remaining > 0:
            diff_parts.append(diff[:remaining])
            diff_chars += min(len(diff), remaining)
        truncated = truncated or before_truncated or candidate_truncated
        expected_before = relative_path not in (change_set.get("added_files") or [])
        expected_candidate = relative_path not in (
            change_set.get("deleted_files") or []
        )
        incomplete = incomplete or (expected_before and not before_present)
        incomplete = incomplete or (expected_candidate and not candidate_present)
        files.append(
            {
                "path": relative_path,
                "before_present": before_present,
                "candidate_present": candidate_present,
                "before_sha256": before_hash,
                "candidate_sha256": candidate_hash,
                "content_truncated": before_truncated or candidate_truncated,
            }
        )

    omitted_files = max(0, len(paths) - _EVALUATOR_DIFF_MAX_FILES)
    if omitted_files:
        truncated = True
    if diff_chars >= _EVALUATOR_DIFF_MAX_CHARS:
        truncated = True
    status = (
        "complete"
        if artifact_path and not truncated and not incomplete
        else "bounded_or_incomplete"
    )
    return {
        "authority": "persisted_task_execution_change_set_artifact",
        "status": status,
        "change_set_id": change_set.get("change_set_id"),
        "task_execution_id": change_set.get("task_execution_id"),
        "artifact_manifest_path": change_set.get("artifact_manifest_path"),
        "artifact_path": artifact_path,
        "modified_files": list(change_set.get("modified_files") or []),
        "added_files": list(change_set.get("added_files") or []),
        "deleted_files": list(change_set.get("deleted_files") or []),
        "files": files,
        "unified_diff": "".join(diff_parts),
        "files_omitted": omitted_files,
        "truncated": truncated,
        "incomplete": incomplete,
    }


def _build_evaluator_verification_evidence(
    orchestration_state: Any, validation: Any
) -> Dict[str, Any]:
    """Project deterministic validation and post-step results for the evaluator."""

    if isinstance(validation, dict):
        details = validation.get("details") or {}
        validation_status = validation.get("status")
        candidate_identity = validation.get("candidate_identity")
    else:
        details = getattr(validation, "details", None) or {}
        validation_status = getattr(validation, "status", None)
        candidate_identity = getattr(validation, "candidate_identity", None)
    raw_quality = details.get("validation_evidence") or {}
    quality_keys = (
        "command_quality",
        "applicable_command_quality",
        "verification_insufficient",
        "requires_independent_evidence",
        "has_independent_regression_test",
        "verification_invalidated_by_later_mutation",
        "command_quality_by_step",
        "semantic_violation_codes",
    )
    quality = {key: raw_quality[key] for key in quality_keys if key in raw_quality}
    plan_by_step = {
        item.get("step_number"): item
        for item in (getattr(orchestration_state, "plan", None) or [])
        if isinstance(item, dict)
    }
    steps: list[Dict[str, Any]] = []
    for result in (getattr(orchestration_state, "execution_results", None) or [])[:20]:
        if isinstance(result, dict):
            step_number = result.get("step_number")
            status = result.get("status")
            files_changed = result.get("files_changed") or []
            verification_output = result.get("verification_output")
            error_message = result.get("error_message") or result.get("error")
        else:
            step_number = getattr(result, "step_number", None)
            status = getattr(result, "status", None)
            files_changed = getattr(result, "files_changed", []) or []
            verification_output = getattr(result, "verification_output", "")
            error_message = getattr(result, "error_message", "")
        plan_step = plan_by_step.get(step_number) or {}
        steps.append(
            {
                "step_number": step_number,
                "status": str(status or ""),
                "verification_command": str(plan_step.get("verification") or ""),
                "files_changed": [str(path) for path in files_changed[:20]],
                "verification_output": str(verification_output or "")[
                    :_EVALUATOR_VERIFICATION_MAX_CHARS
                ],
                "error": str(error_message or "")[:500],
            }
        )
    return {
        "authority": "deterministic_candidate_validator_and_execution_records",
        "validation_status": validation_status,
        "candidate_identity": candidate_identity,
        "quality": quality,
        "steps": steps,
        "independent_evidence": {
            key: quality[key]
            for key in (
                "requires_independent_evidence",
                "has_independent_regression_test",
            )
            if key in quality
        },
    }


def _run_evaluator(
    *,
    runtime_service: Any,
    orchestration_state: Any,
    prompt: str,
    summary: str,
    task_execution_id: Optional[int] = None,
    candidate_evidence: Optional[Dict[str, Any]] = None,
    verification_evidence: Any = None,
    emit_live: Any,
    logger: Any,
) -> Dict[str, Any]:
    """Run an independent QA evaluation pass after structural validation passes.

    The evaluator is intentionally separate from the generator: it receives the
    task goal, the execution record, and the summary, then grades the result
    against concrete criteria. Any non-PASS verdict (NEEDS_REVIEW, UNKNOWN,
    ERROR) is surfaced to callers so auto-publish paths can hold the workspace
    for review before promotion.
    """
    evaluator_invocation_id = uuid.uuid4().hex
    evaluator_diagnostics: Optional[Dict[str, Any]] = None
    runtime_result: Any = None
    runtime_exception: Optional[BaseException] = None
    durable_diagnostics_written = False

    def persist_diagnostics(verdict: str, diagnostics: Dict[str, Any]) -> None:
        nonlocal durable_diagnostics_written
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=getattr(orchestration_state, "session_id", None),
            task_id=getattr(orchestration_state, "task_id", None),
            event_type=EventType.EVALUATOR_RESULT,
            details={
                "verdict": verdict,
                "reasoning_artifact_used": bool(
                    getattr(orchestration_state, "reasoning_artifact", None)
                ),
                "evaluator_diagnostics": diagnostics,
            },
            phase="evaluation",
            coordinator="CompletionCoordinator",
        )
        durable_diagnostics_written = True

    try:
        reasoning_artifact = (
            getattr(orchestration_state, "reasoning_artifact", None) or {}
        )
        reasoning_summary = json.dumps(
            {
                "intent": reasoning_artifact.get("intent"),
                "planned_actions": list(
                    reasoning_artifact.get("planned_actions") or []
                )[:6],
                "verification_plan": list(
                    reasoning_artifact.get("verification_plan") or []
                )[:6],
            },
            ensure_ascii=True,
            indent=2,
        )
        plan_intent = json.dumps(
            list(getattr(orchestration_state, "plan", None) or [])[:10],
            ensure_ascii=True,
            indent=2,
            default=str,
        )
        steps_text = "\n".join(
            (
                f"- {r.get('step_title', r.get('step', ''))}: {r.get('status', '')}"
                if isinstance(r, dict)
                else f"- {r}"
            )
            for r in (orchestration_state.execution_results or [])
        )
        changed_files_text = "\n".join(
            f"- {f}"
            for f in (getattr(orchestration_state, "changed_files", []) or [])[:30]
        )
        actual_candidate = _build_evaluator_candidate_evidence(candidate_evidence)
        verification = _build_evaluator_verification_evidence(
            orchestration_state, verification_evidence
        )
        evaluator_prompt = (
            "You are an independent QA evaluator. Grade the following completed task.\n\n"
            f"## TASK_OBJECTIVE\n{prompt}\n\n"
            "## PLAN_INTENT (advisory; not proof of implementation)\n"
            f"{plan_intent}\n\n"
            "## MODEL_GENERATED_SUMMARY (advisory only)\n"
            f"Control-plane reasoning artifact:\n{reasoning_summary}\n\n"
            f"## Steps executed\n{steps_text or '(none recorded)'}\n\n"
            f"## Files changed\n{changed_files_text or '(none recorded)'}\n\n"
            f"Agent summary:\n{summary[:600] or '(no summary)'}\n\n"
            "## ACTUAL_CANDIDATE_CHANGE (AUTHORITATIVE_CANDIDATE_EVIDENCE)\n"
            f"{json.dumps(actual_candidate, ensure_ascii=True, indent=2)}\n\n"
            "## VERIFICATION_EVIDENCE (AUTHORITATIVE_VERIFICATION_EVIDENCE)\n"
            f"{json.dumps(verification, ensure_ascii=True, indent=2)}\n\n"
            "## VERIFICATION_QUALITY\n"
            f"{json.dumps(verification.get('quality') or {}, ensure_ascii=True, indent=2)}\n\n"
            "## INDEPENDENT_EVIDENCE\n"
            f"{json.dumps(verification.get('independent_evidence') or {}, ensure_ascii=True, indent=2)}\n\n"
            "Plan intent is not proof of implementation. Smoke or structural verification is not proof of Product behavior. "
            "If authoritative Candidate evidence is unavailable, bounded, truncated, or conflicts with a claim, return NEEDS_REVIEW and do not award unsupported correctness credit.\n\n"
            "## Evaluation criteria\n"
            "1. **Goal coverage** – Does the work address the full task goal? (0–3)\n"
            "   Check alignment with the reasoning artifact intent and planned actions.\n"
            "2. **No regressions** – Are there signs of broken functionality? (0–2)\n"
            "3. **Code quality** – Is the implementation complete, not stubbed? (0–2)\n"
            "4. **File correctness** – Do the changed files match what the task requires? (0–3)\n\n"
            "Return only the following format. Do not include a preamble, heading, explanation, or Markdown code fence.\n"
            "Use exactly one score field per line, exactly one total score line, exactly one standalone verdict line, and a separate notes line.\n"
            "SCORES:\n"
            "goal=X/3\n"
            "regressions=X/2\n"
            "quality=X/2\n"
            "files=X/3\n"
            "TOTAL: X/10\n"
            "VERDICT: PASS or NEEDS_REVIEW\n"
            "NOTES: <brief explanation>\n"
            "The verdict line must begin at the start of its own line and contain only VERDICT: PASS or VERDICT: NEEDS_REVIEW. Do not put a verdict inline with another field.\n"
            "NOTES must be the final content line. After the notes line, output only permitted trailing whitespace.\n"
        )
        execute_task = runtime_service.execute_task
        runtime_kwargs: Dict[str, Any] = {
            "timeout_seconds": COMPLETION_REPAIR_TIMEOUT_SECONDS
        }
        try:
            execute_parameters = inspect.signature(execute_task).parameters
        except (TypeError, ValueError):
            execute_parameters = {}
        accepts_extra_keywords = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in execute_parameters.values()
        )
        # Diagnostic capture is an optional runtime capability. Keep older or
        # test runtimes callable while passing the metadata to OpenClaw, whose
        # execute_task signature explicitly supports these keywords.
        diagnostic_kwargs: Dict[str, Any] = {
            "diagnostic_label": "EVALUATOR_RESPONSE_EVIDENCE",
            "diagnostic_metadata": {
                "task_execution_id": task_execution_id,
                "evaluator_invocation_id": evaluator_invocation_id,
            },
        }
        # P50-CORE-13: like Discovery on this runtime, the evaluator takes the
        # reasoning control of Planning's generation contract where the backend
        # declares one, so reasoning cannot consume the verdict. Backends
        # without the contract keep their exact call.
        from app.services.agents.runtime_invocation import RuntimeInvocationOptions
        from app.services.orchestration.planning.planner import PlannerService

        generation_contract = PlannerService.planning_generation_invocation_options(
            runtime_service
        )
        if generation_contract is not None:
            diagnostic_kwargs["invocation_options"] = RuntimeInvocationOptions(
                reasoning_enabled=generation_contract.reasoning_enabled
            )
        for name, value in diagnostic_kwargs.items():
            parameter = execute_parameters.get(name)
            if accepts_extra_keywords or (
                parameter is not None
                and parameter.kind
                in {
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                }
            ):
                runtime_kwargs[name] = value
        runtime_result = asyncio.run(execute_task(evaluator_prompt, **runtime_kwargs))
        runtime_status = (
            runtime_result.get("status") if isinstance(runtime_result, dict) else None
        )
        evaluator_diagnostics = _build_evaluator_response_diagnostics(
            runtime_result=runtime_result,
            runtime_exception=None,
            task_execution_id=task_execution_id,
            evaluator_invocation_id=evaluator_invocation_id,
            runtime_status=runtime_status,
        )
        if runtime_status != "completed":
            error = (
                "Evaluator runtime did not report successful completion "
                f"(status={runtime_status!r})"
            )
            persist_diagnostics("ERROR", evaluator_diagnostics)
            logger.warning(
                "[EVALUATOR] QA runtime returned non-success status: %r",
                runtime_status,
            )
            return {
                "verdict": "ERROR",
                "error": error,
                "diagnostics": evaluator_diagnostics,
            }
        eval_output = (
            runtime_result.get("output", "")
            if isinstance(runtime_result, dict)
            else str(runtime_result)
        )
        # PASS must be stated explicitly by the evaluator.  Empty or
        # non-assessment output is UNKNOWN, never a Product-defaulted PASS.
        verdict = "UNKNOWN"
        if "VERDICT: NEEDS_REVIEW" in eval_output.upper():
            verdict = "NEEDS_REVIEW"
        elif _evaluator_pass_stated(eval_output):
            verdict = "PASS"
        log_level = "INFO" if verdict == "PASS" else "WARN"
        persist_diagnostics(verdict, evaluator_diagnostics)
        try:
            emit_live(
                log_level,
                f"[EVALUATOR] QA verdict: {verdict}",
                metadata={
                    "phase": "evaluation",
                    "verdict": verdict,
                    "evaluator_diagnostics": evaluator_diagnostics,
                },
            )
        except Exception as emit_error:
            logger.warning(
                "[EVALUATOR] live diagnostic notification failed: %s",
                type(emit_error).__name__,
            )
        return {
            "verdict": verdict,
            "output": eval_output[:800],
            "diagnostics": evaluator_diagnostics,
            "candidate_evidence_status": actual_candidate["status"],
        }
    except asyncio.CancelledError as e:
        runtime_exception = e
        evaluator_diagnostics = _build_evaluator_response_diagnostics(
            runtime_result=runtime_result,
            runtime_exception=e,
            task_execution_id=task_execution_id,
            evaluator_invocation_id=evaluator_invocation_id,
            runtime_status=None,
        )
        if not durable_diagnostics_written:
            try:
                persist_diagnostics("ERROR", evaluator_diagnostics)
            except Exception as persistence_error:
                logger.warning(
                    "[EVALUATOR] diagnostic evidence persistence failed: %s",
                    type(persistence_error).__name__,
                )
        logger.warning("[EVALUATOR] QA execution interrupted")
        return {
            "verdict": "ERROR",
            "error": "Evaluator execution interrupted",
            "diagnostics": evaluator_diagnostics,
        }
    except Exception as e:
        runtime_exception = e
        evaluator_diagnostics = evaluator_diagnostics or (
            _build_evaluator_response_diagnostics(
                runtime_result=runtime_result,
                runtime_exception=e,
                task_execution_id=task_execution_id,
                evaluator_invocation_id=evaluator_invocation_id,
                runtime_status=(
                    runtime_result.get("status")
                    if isinstance(runtime_result, dict)
                    else None
                ),
            )
        )
        if not durable_diagnostics_written:
            try:
                persist_diagnostics("ERROR", evaluator_diagnostics)
            except Exception as persistence_error:
                logger.warning(
                    "[EVALUATOR] diagnostic evidence persistence failed: %s",
                    type(persistence_error).__name__,
                )
        logger.warning("[EVALUATOR] QA evaluation failed: %s", type(e).__name__)
        return {
            "verdict": "ERROR",
            "error": f"Evaluator execution failed ({type(e).__name__})",
            "diagnostics": evaluator_diagnostics,
        }


def _build_evaluator_response_diagnostics(
    *,
    runtime_result: Any,
    runtime_exception: Optional[BaseException],
    task_execution_id: Optional[int],
    evaluator_invocation_id: str,
    runtime_status: Optional[str],
) -> Dict[str, Any]:
    runtime_details: Dict[str, Any] = {}
    if isinstance(runtime_result, dict):
        candidate = runtime_result.get("runtime_diagnostics")
        if isinstance(candidate, dict):
            runtime_details = candidate
    if not runtime_details and runtime_exception is not None:
        candidate = getattr(runtime_exception, "runtime_diagnostics", None)
        if isinstance(candidate, dict):
            runtime_details = candidate
    response_details = runtime_details.get("response_diagnostics")
    if not isinstance(response_details, dict):
        response_details = {}

    timed_out = bool(
        runtime_details.get("timed_out") or runtime_details.get("no_output_timeout")
    ) or isinstance(runtime_exception, TimeoutError)
    interrupted = (
        bool(runtime_details.get("cancelled"))
        or (runtime_details.get("activity_classification") == "caller_cancelled")
        or isinstance(runtime_exception, asyncio.CancelledError)
    )
    diagnostic_category = response_details.get("diagnostic_category")
    if timed_out:
        diagnostic_category = "TIMEOUT"
    elif interrupted:
        diagnostic_category = "INTERRUPTED"

    allowed_categories = {
        "EMPTY_STDOUT",
        "STDERR_DIAGNOSTIC_ONLY",
        "JSON_PARSE_FAILED",
        "UNSUPPORTED_RESPONSE_ENVELOPE",
        "EMPTY_ASSISTANT_CONTENT",
        "TIMEOUT",
        "INTERRUPTED",
        "VALID_ASSISTANT_CONTENT_EXTRACTED",
    }
    if diagnostic_category not in allowed_categories:
        diagnostic_category = None

    allowed_fields = {
        "finalAssistantVisibleText",
        "final_assistant_visible_text",
        "text",
        "output_text",
        "content_text",
        "content",
        "message",
        "payloads",
    }
    recognized_fields_value = response_details.get(
        "recognized_assistant_content_fields"
    )
    recognized_fields = (
        [field for field in recognized_fields_value if field in allowed_fields]
        if isinstance(recognized_fields_value, list)
        else None
    )
    selected_field = response_details.get("selected_assistant_content_field")
    if selected_field not in allowed_fields | {
        "GENERIC_TEXT_FALLBACK",
        "PLAIN_TEXT_FALLBACK",
        "JSON_STRING",
    }:
        selected_field = None
    selected_source = response_details.get("selected_assistant_content_source")
    if selected_source not in {"stdout", "stderr"}:
        selected_source = None

    return {
        "task_execution_id": task_execution_id,
        "evaluator_invocation_id": evaluator_invocation_id,
        "cli_return_code": (
            runtime_details.get("return_code")
            if type(runtime_details.get("return_code")) is int
            else None
        ),
        "runtime_duration_seconds": runtime_details.get("duration_seconds"),
        "timeout_category": ("TIMEOUT" if timed_out else None),
        "interruption_category": ("CALLER_CANCELLED" if interrupted else None),
        "stdout_byte_length": runtime_details.get("stdout_byte_length"),
        "stderr_byte_length": runtime_details.get("stderr_byte_length"),
        "stdout_sha256": runtime_details.get("stdout_sha256"),
        "stderr_sha256": runtime_details.get("stderr_sha256"),
        "json_parsing_outcome": response_details.get("json_parsing_outcome"),
        "parsed_envelope_type": response_details.get("parsed_envelope_type"),
        "recognized_assistant_content_fields": recognized_fields,
        "selected_assistant_content_source": selected_source,
        "selected_assistant_content_field": selected_field,
        "assistant_content_nonempty": (
            response_details.get("assistant_content_nonempty")
            if type(response_details.get("assistant_content_nonempty")) is bool
            else None
        ),
        "diagnostic_category": diagnostic_category,
        "extraction_failure_category": (
            None
            if diagnostic_category == "VALID_ASSISTANT_CONTENT_EXTRACTED"
            else diagnostic_category
        ),
        "final_runtime_status": runtime_status,
        "capture_policy": "metadata_only",
    }


_PROGRESS_NOTES_COMMANDS_CAP = 10
_PROGRESS_NOTES_COMMAND_MAX_CHARS = 120


def _extract_progress_notes_commands(orchestration_state: Any) -> list:
    """Return deduplicated command strings from successfully completed plan steps.

    Correlates plan step commands with execution_results (success-only) by
    step_number. Caps at _PROGRESS_NOTES_COMMANDS_CAP entries.
    """
    successful_step_numbers: set = set()
    for r in getattr(orchestration_state, "execution_results", None) or []:
        n = (
            r.step_number
            if hasattr(r, "step_number")
            else (r.get("step_number") if isinstance(r, dict) else None)
        )
        if n is not None:
            successful_step_numbers.add(n)

    seen: set = set()
    commands: list = []
    for step in getattr(orchestration_state, "plan", None) or []:
        if not isinstance(step, dict):
            continue
        if step.get("step_number") not in successful_step_numbers:
            continue
        for cmd in step.get("commands") or []:
            cmd = str(cmd or "").strip()
            if cmd and cmd not in seen:
                seen.add(cmd)
                commands.append(cmd)
                if len(commands) >= _PROGRESS_NOTES_COMMANDS_CAP:
                    return commands
    return commands


def _write_progress_notes(
    *,
    orchestration_state: Any,
    task: Any,
    prompt: str,
    summary: str,
    logger: Any,
) -> None:
    """Append a structured completion entry to .agent/progress_notes.md.

    This replaces git commits as the session artifact bridge when the project is
    not version-controlled.  The orient phase in worker.py reads this file before
    planning to give the next run full context on what was already done.
    """
    try:
        project_dir = getattr(orchestration_state, "project_dir", None)
        if not project_dir:
            return
        notes_dir = Path(project_dir) / ".agent"
        notes_dir.mkdir(parents=True, exist_ok=True)
        ensure_shared_permissions(notes_dir)
        notes_path = notes_dir / "progress_notes.md"

        completed_steps = [
            r.get("step_title", r.get("step", "")) if isinstance(r, dict) else str(r)
            for r in (orchestration_state.execution_results or [])
        ]
        changed_files = getattr(orchestration_state, "changed_files", []) or []
        task_title = getattr(task, "title", "") or prompt[:80]

        entry_lines = [
            f"\n## {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} — {task_title}",
            "",
            f"**Steps completed ({len(completed_steps)}):**",
        ]
        for step in completed_steps[:20]:
            entry_lines.append(f"- {step}")
        if changed_files:
            entry_lines.append("")
            entry_lines.append(f"**Files changed ({len(changed_files)}):**")
            for f in changed_files[:30]:
                entry_lines.append(f"- {f}")
        if summary:
            entry_lines.append("")
            entry_lines.append("**Summary:**")
            entry_lines.append(summary[:800])
        known_good_cmds = _extract_progress_notes_commands(orchestration_state)
        if known_good_cmds:
            entry_lines.append("")
            entry_lines.append("**Known good commands:**")
            for cmd in known_good_cmds:
                entry_lines.append(f"- {cmd[:_PROGRESS_NOTES_COMMAND_MAX_CHARS]}")
        entry_lines.append("")

        with open(notes_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(entry_lines))
        ensure_shared_permissions(notes_path)
        logger.info("[PROGRESS] Progress notes written to %s", notes_path)
    except Exception as e:
        logger.warning("[PROGRESS] Failed to write progress notes: %s", e)

    try:
        from app.services.orchestration.repo_memory import write_repo_memory

        write_repo_memory(
            project_dir=getattr(orchestration_state, "project_dir", None),
            _logger=logger,
        )
    except Exception as exc:
        logger.warning("[REPO_MEMORY] Unexpected error during write: %s", exc)
