"""Checkpoint, logging, validation, and event persistence helpers for orchestration."""

from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import time
import uuid
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy.orm import Session

from app.models import (
    LogEntry,
    Session as SessionModel,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskStatus,
)
from app.services.workspace.control_state_paths import (
    FAMILY_EVENTS,
    FAMILY_FINGERPRINTS,
    coerce_control_state_location,
    control_state_family_dir,
    control_state_location_for,
    control_state_read_path,
    legacy_control_state_family_dir,
    project_control_state_location,
)
from app.services.workspace.permissions import ensure_shared_permissions
from app.services.workspace.checkpoint_service import CheckpointService
from app.services.orchestration.prompt_templates import OrchestrationState, StepResult
from app.services.workspace.control_state_paths import control_state_of

from ..events.event_types import EventType
from ..policy import MAX_STEP_ATTEMPTS
from ..types import FailureEnvelope, ValidationVerdict


logger = logging.getLogger(__name__)


class VerificationEvidencePersistenceError(RuntimeError):
    """Raised when a required verification result cannot be made durable."""


class DuplicateInvocationProjectionError(RuntimeError):
    """Raised when an invocation projection identifier is already journaled."""


_PRIVATE_VERIFICATION_OUTPUT_MAX_BYTES = 4096
_PRIVATE_VERIFICATION_COMMAND_MAX_BYTES = 4096


@dataclass
class CheckpointContext:
    task_id: Optional[int] = None
    task_description: Optional[str] = None
    project_name: Optional[str] = None
    project_context: Optional[str] = None
    task_subfolder: Optional[str] = None
    workspace_path_override: Optional[str] = None
    human_guidance: str = ""

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CheckpointContext":
        return cls(
            task_id=d.get("task_id"),
            task_description=d.get("task_description"),
            project_name=d.get("project_name"),
            project_context=d.get("project_context"),
            task_subfolder=d.get("task_subfolder"),
            workspace_path_override=d.get("workspace_path_override"),
            human_guidance=d.get("human_guidance", ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CheckpointData:
    session_id: int
    checkpoint_name: str
    context: CheckpointContext
    orchestration_state: Dict[str, Any]
    current_step_index: Optional[int] = None
    step_results: List[Dict[str, Any]] = field(default_factory=list)
    created_at: Optional[str] = None

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CheckpointData":
        return cls(
            session_id=d.get("session_id", 0),
            checkpoint_name=d.get("checkpoint_name", "autosave_latest"),
            context=CheckpointContext.from_dict(d.get("context", {}) or {}),
            orchestration_state=d.get("orchestration_state", {}) or {},
            current_step_index=d.get("current_step_index"),
            step_results=d.get("step_results", []) or [],
            created_at=d.get("created_at"),
        )


def _event_journal_filename(session_id: int, task_id: int) -> str:
    return f"session_{session_id}_task_{task_id}.jsonl"


def _orchestration_event_log_path(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> Path:
    """Authoritative (write) journal path for one session/task pair."""
    return control_state_family_dir(
        project_dir, FAMILY_EVENTS, project_id=project_id
    ) / _event_journal_filename(session_id, task_id)


def _legacy_orchestration_event_log_path(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> Path:
    """Historical project-root journal path, for compatibility reads only."""
    return legacy_control_state_family_dir(
        project_dir, FAMILY_EVENTS, project_id=project_id
    ) / _event_journal_filename(session_id, task_id)


def _event_journal_read_paths(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> List[Path]:
    """Historical journal first, then the relocated one.

    Writes for a given session/task stop in the legacy journal at the cutover
    and continue in the runtime-root journal, so legacy-then-current is the
    chronological order of the combined stream. The two paths are identical for
    a legacy-scoped location, in which case only one is read.
    """
    location = coerce_control_state_location(project_dir, project_id=project_id)
    current = _orchestration_event_log_path(location, session_id, task_id)
    legacy = _legacy_orchestration_event_log_path(location, session_id, task_id)
    if legacy == current:
        return [current]
    return [legacy, current]


def _session_fingerprint_index_path(
    workspace_path: Any,
    session_id: int,
    *,
    project_id: Optional[int] = None,
) -> Path:
    """Authoritative (write) path for a session fingerprint index."""
    return (
        control_state_family_dir(
            workspace_path, FAMILY_FINGERPRINTS, project_id=project_id
        )
        / f"session_{session_id}.json"
    )


def _session_fingerprint_index_read_path(
    workspace_path: Any,
    session_id: int,
    *,
    project_id: Optional[int] = None,
) -> Path:
    """New-first, legacy-fallback path for a session fingerprint index.

    A fingerprint index is a latest-value record for one session, rewritten
    atomically in place and read back with a freshness bound; there is no
    history to merge, so the relocated file simply supersedes the legacy one.
    """
    return control_state_read_path(
        workspace_path,
        FAMILY_FINGERPRINTS,
        f"session_{session_id}.json",
        project_id=project_id,
    )


def write_session_fingerprint_index(
    workspace_path: Any,
    session_id: int,
    fingerprint: Dict[str, Any],
    *,
    project_id: Optional[int] = None,
) -> None:
    path = _session_fingerprint_index_path(
        workspace_path, session_id, project_id=project_id
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**fingerprint, "indexed_at": datetime.now(UTC).isoformat()}
    try:
        _write_json_payload_atomic(path, payload)
    except OSError:
        pass


def read_session_fingerprint_index(
    workspace_path: Any,
    session_id: int,
    *,
    max_age_seconds: int = 300,
    project_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    path = _session_fingerprint_index_read_path(
        workspace_path, session_id, project_id=project_id
    )
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        indexed_at_str = data.get("indexed_at")
        if indexed_at_str and max_age_seconds > 0:
            try:
                indexed_at = datetime.fromisoformat(indexed_at_str)
                if indexed_at.tzinfo is None:
                    indexed_at = indexed_at.replace(tzinfo=UTC)
                age = (datetime.now(UTC) - indexed_at).total_seconds()
                if age > max_age_seconds:
                    return None
            except ValueError:
                return None
        return data
    except (OSError, json.JSONDecodeError):
        return None


def _apply_counterfactual_overrides_to_checkpoint(
    checkpoint: Dict[str, Any],
    *,
    overrides: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Apply variable overrides to a checkpoint payload for counterfactual replay.

    Returns (modified_checkpoint, applied_overrides, deferred_overrides).
    applied_overrides: overrides woven directly into checkpoint state.
    deferred_overrides: overrides stored in context.replay_overrides for the executor.
    """
    import copy

    modified = copy.deepcopy(checkpoint)
    applied: Dict[str, Any] = {}
    deferred: Dict[str, Any] = {}

    orchestration_state = modified.get("orchestration_state") or {}

    step_from_index = overrides.get("step_from_index")
    if step_from_index is not None:
        plan = orchestration_state.get("plan") or []
        clamped = max(0, min(int(step_from_index), max(0, len(plan) - 1)))
        orchestration_state["current_step_index"] = clamped
        orchestration_state["debug_attempts"] = []
        orchestration_state["execution_results"] = [
            r
            for r in (orchestration_state.get("execution_results") or [])
            if (int(r.get("step_number") or 1) - 1) < clamped
        ]
        modified["orchestration_state"] = orchestration_state
        modified["current_step_index"] = clamped
        modified["step_results"] = [
            r
            for r in (modified.get("step_results") or [])
            if (int(r.get("step_number") or 1) - 1) < clamped
        ]
        applied["step_from_index"] = clamped

    replay_overrides: Dict[str, Any] = {}
    for key in ("policy_profile", "model_family", "adaptation_profile"):
        val = overrides.get(key)
        if val is not None:
            replay_overrides[key] = val
            deferred[key] = val
    if replay_overrides:
        context = dict(modified.get("context") or {})
        context["replay_overrides"] = replay_overrides
        modified["context"] = context

    return modified, applied, deferred


def _state_snapshot_filename(session_id: int, task_id: int) -> str:
    return f"session_{session_id}_task_{task_id}_state_snapshots.jsonl"


def _orchestration_state_snapshot_log_path(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> Path:
    """Authoritative (write) snapshot journal path."""
    return control_state_family_dir(
        project_dir, FAMILY_EVENTS, project_id=project_id
    ) / _state_snapshot_filename(session_id, task_id)


def _state_snapshot_read_paths(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> List[Path]:
    """Historical snapshot journal first, then the relocated one."""
    location = coerce_control_state_location(project_dir, project_id=project_id)
    current = _orchestration_state_snapshot_log_path(location, session_id, task_id)
    legacy = legacy_control_state_family_dir(
        location, FAMILY_EVENTS
    ) / _state_snapshot_filename(session_id, task_id)
    if legacy == current:
        return [current]
    return [legacy, current]


def _safe_jsonl_length(log_path: Path) -> int:
    if not log_path.exists():
        return 0
    try:
        with log_path.open("r", encoding="utf-8") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


_WORKSPACE_HASH_CACHE: Dict[str, tuple[float, Optional[str]]] = {}
_WORKSPACE_HASH_CACHE_TTL_SECONDS = 1.0


def _normalize_path_ownership_to_parent(path: Path) -> None:
    if not hasattr(os, "chown"):
        return
    try:
        owner = path.parent.stat()
        os.chown(path, owner.st_uid, owner.st_gid)
    except PermissionError:
        return
    except OSError:
        return


def _write_json_payload_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ensure_shared_permissions(path.parent)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temp_path = Path(handle.name)
        handle.write(json.dumps(payload, default=str))
        handle.flush()
        os.fsync(handle.fileno())
    _normalize_path_ownership_to_parent(temp_path)
    ensure_shared_permissions(temp_path)
    temp_path.replace(path)
    _normalize_path_ownership_to_parent(path)
    ensure_shared_permissions(path)


def _append_jsonl_line(log_path: Path, payload: Dict[str, Any]) -> None:
    from app.services.workspace.file_lock import fcntl

    log_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_shared_permissions(log_path.parent)
    lock_path = log_path.with_suffix(f"{log_path.suffix}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        _normalize_path_ownership_to_parent(lock_path)
        ensure_shared_permissions(lock_path)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, default=str) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            _normalize_path_ownership_to_parent(log_path)
            ensure_shared_permissions(log_path)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def append_invocation_projection_event(
    *,
    project_dir: Any,
    project_id: int,
    session_id: int,
    task_id: int,
    invocation_attempt_id: str,
    details: Mapping[str, Any],
) -> Dict[str, Any]:
    """Atomically append a validated, content-free attempt identity projection."""

    from app.services.orchestration.invocation_provenance import (
        validate_invocation_projection,
    )
    from app.services.workspace.file_lock import fcntl

    location = coerce_control_state_location(project_dir, project_id=project_id)
    log_path = _orchestration_event_log_path(location, session_id, task_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ensure_shared_permissions(log_path.parent)
    lock_path = log_path.with_suffix(f"{log_path.suffix}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        _normalize_path_ownership_to_parent(lock_path)
        ensure_shared_permissions(lock_path)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            execution_id = details.get("task_execution_id")
            request_id = details.get("celery_request_id")
            previous_attempts: list[int] = []
            if log_path.exists():
                with log_path.open("r", encoding="utf-8") as reader:
                    for line in reader:
                        try:
                            item = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if not isinstance(item, dict):
                            continue
                        prior = item.get("details")
                        if item.get("event_id") == invocation_attempt_id or (
                            isinstance(prior, Mapping)
                            and prior.get("invocation_attempt_id")
                            == invocation_attempt_id
                        ):
                            raise DuplicateInvocationProjectionError(
                                "invocation projection identifier already exists"
                            )
                        if not isinstance(prior, Mapping):
                            continue
                        same_execution = (
                            type(execution_id) is int
                            and execution_id > 0
                            and prior.get("task_execution_id") == execution_id
                        )
                        same_request = (
                            isinstance(request_id, str)
                            and bool(request_id)
                            and prior.get("celery_request_id") == request_id
                        )
                        if same_execution or same_request:
                            prior_number = prior.get("attempt_number")
                            if type(prior_number) is int and prior_number > 0:
                                previous_attempts.append(prior_number)
            attempt_number = max(previous_attempts, default=0) + 1
            projection_input = dict(details)
            projection_input["invocation_attempt_id"] = invocation_attempt_id
            projection_input["durable_journal_reference"] = invocation_attempt_id
            projection_input["attempt_number"] = (
                attempt_number
                if type(execution_id) is int
                and execution_id > 0
                or execution_id is None
                and isinstance(request_id, str)
                and request_id
                else None
            )
            validated = validate_invocation_projection(projection_input)
            if (
                validated["project_id"] != project_id
                or validated["session_id"] != session_id
                or validated["task_id"] != task_id
            ):
                raise ValueError("invocation projection journal identity mismatch")
            payload: Dict[str, Any] = {
                "event_id": invocation_attempt_id,
                "timestamp": datetime.now(UTC).isoformat(),
                "event_type": EventType.INVOCATION_PROJECTION,
                "session_id": session_id,
                "task_id": task_id,
                "parent_event_id": None,
                "details": validated,
            }
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            _normalize_path_ownership_to_parent(log_path)
            ensure_shared_permissions(log_path)
            return payload
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _compute_workspace_hash(project_dir: Any) -> Optional[str]:
    path = Path(project_dir)
    if not path.exists() or not path.is_dir():
        return None
    cache_key = str(path.resolve())
    now = time.monotonic()
    cached = _WORKSPACE_HASH_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _WORKSPACE_HASH_CACHE_TTL_SECONDS:
        return cached[1]

    digest = hashlib.sha256()
    try:
        for file_path in sorted(
            item
            for item in path.rglob("*")
            if item.is_file() and ".agent" not in item.parts
        ):
            rel_path = file_path.relative_to(path)
            stat = file_path.stat()
            digest.update(str(rel_path).encode("utf-8", errors="ignore"))
            digest.update(str(stat.st_size).encode("utf-8"))
            digest.update(str(int(stat.st_mtime_ns)).encode("utf-8"))
    except OSError:
        return None
    result = digest.hexdigest()
    _WORKSPACE_HASH_CACHE[cache_key] = (now, result)
    return result


def _build_health_inputs(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    non_health_events = [
        event
        for event in events
        if event.get("event_type") != EventType.HEALTH_SCORE_UPDATED
    ]
    recent = non_health_events[-25:]
    tool_failures = sum(
        1 for event in recent if event.get("event_type") == EventType.TOOL_FAILED
    )
    retries = sum(
        1 for event in recent if event.get("event_type") == EventType.RETRY_ENTERED
    )
    repairs = sum(
        1
        for event in recent
        if event.get("event_type")
        in {
            EventType.REPAIR_GENERATED,
            EventType.REPAIR_APPLIED,
            EventType.REPAIR_REJECTED,
        }
    )
    validation_warnings = 0
    validation_failures = 0
    same_tool_streak = 0
    current_same_tool_streak = 1
    last_tool_name: Optional[str] = None
    for event in recent:
        if event.get("event_type") == EventType.VALIDATION_RESULT:
            status = ((event.get("details") or {}).get("status") or "").lower()
            if status == "warning":
                validation_warnings += 1
            elif status in {"rejected", "repair_required"}:
                validation_failures += 1

        if event.get("event_type") != EventType.TOOL_INVOKED:
            continue
        tool_name = str((event.get("details") or {}).get("tool_name") or "").strip()
        if not tool_name:
            continue
        if tool_name == last_tool_name:
            current_same_tool_streak += 1
        else:
            current_same_tool_streak = 1
            last_tool_name = tool_name
        same_tool_streak = max(same_tool_streak, current_same_tool_streak)

    score = 100
    score -= tool_failures * 18
    score -= retries * 10
    score -= repairs * 8
    score -= validation_warnings * 6
    score -= validation_failures * 12
    score -= max(0, same_tool_streak - 2) * 5

    return {
        "score": max(0, min(100, score)),
        "inputs": {
            "tool_failures": tool_failures,
            "retries": retries,
            "repairs": repairs,
            "validation_warnings": validation_warnings,
            "validation_failures": validation_failures,
            "same_tool_streak": same_tool_streak,
            "window_event_count": len(recent),
        },
    }


def _extract_declared_intent(step_description: str) -> str:
    text = str(step_description or "").strip()
    if not text:
        return "unknown"
    lowered = text.lower()
    for marker in ("create ", "update ", "edit ", "fix ", "verify ", "test "):
        if marker in lowered:
            start = lowered.find(marker)
            return text[start : start + 120].strip()
    return text[:120]


def _normalize_text_tokens(values: List[str]) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        for token in re.findall(r"[a-z0-9_./-]+", str(value or "").lower()):
            if len(token) >= 3:
                tokens.add(token)
    return tokens


def _append_health_score_update(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
) -> Optional[Dict[str, Any]]:
    events = read_orchestration_events(project_dir, session_id, task_id)
    if not events:
        return None

    health_events = [
        event
        for event in events
        if event.get("event_type") == EventType.HEALTH_SCORE_UPDATED
    ]
    latest_health = health_events[-1] if health_events else None
    health_inputs = _build_health_inputs(events)
    score = int(health_inputs["score"])
    previous_score = None
    if latest_health:
        previous_score = (latest_health.get("details") or {}).get("score")
    if previous_score == score:
        return latest_health

    slope = None
    if isinstance(previous_score, int):
        slope = score - previous_score

    return append_orchestration_event(
        project_dir=project_dir,
        session_id=session_id,
        task_id=task_id,
        event_type=EventType.HEALTH_SCORE_UPDATED,
        details={
            "score": score,
            "slope": slope,
            "previous_score": previous_score,
            **health_inputs["inputs"],
        },
    )


def emit_intent_outcome_mismatch(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
    step_index: int,
    step_description: str,
    expected_files: List[str],
    actual_files: List[str],
    actual_tool_calls: List[str],
    parent_event_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    expected_files = list(dict.fromkeys(expected_files or []))
    actual_files = list(dict.fromkeys(actual_files or []))
    actual_tool_calls = list(dict.fromkeys(actual_tool_calls or []))
    expected_tokens = _normalize_text_tokens(
        expected_files + [step_description, _extract_declared_intent(step_description)]
    )
    actual_tokens = _normalize_text_tokens(actual_files + actual_tool_calls)
    missing_expected_files = sorted(set(expected_files) - set(actual_files))
    overlap = len(expected_tokens & actual_tokens)
    expected_signal = max(1, len(expected_files) + min(5, len(expected_tokens)))
    mismatch_score = max(
        0,
        min(
            100,
            int(
                (len(missing_expected_files) * 25)
                + (30 if actual_tool_calls and overlap == 0 else 0)
                + max(0, 20 - overlap * 4)
            ),
        ),
    )
    if mismatch_score < 40:
        return None

    last_mismatch = find_latest_orchestration_event(
        project_dir,
        session_id,
        task_id,
        event_types={EventType.INTENT_OUTCOME_MISMATCH},
    )
    last_details = (last_mismatch or {}).get("details") or {}
    if (
        last_details.get("step_index") == step_index
        and last_details.get("mismatch_score") == mismatch_score
    ):
        return None

    return append_orchestration_event(
        project_dir=project_dir,
        session_id=session_id,
        task_id=task_id,
        event_type=EventType.INTENT_OUTCOME_MISMATCH,
        parent_event_id=parent_event_id,
        details={
            "step_index": step_index,
            "declared_intent": _extract_declared_intent(step_description),
            "expected_artifacts": expected_files[:10],
            "actual_files": actual_files[:10],
            "actual_tool_calls": actual_tool_calls[:10],
            "missing_expected_files": missing_expected_files[:10],
            "mismatch_score": mismatch_score,
            "overlap_signals": overlap,
            "expected_signal_count": expected_signal,
        },
    )


def maybe_emit_divergence_detected(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
    parent_event_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    events = read_orchestration_events(project_dir, session_id, task_id)
    if len(events) < 2:
        return None

    latest_divergence = None
    for event in reversed(events):
        if event.get("event_type") == EventType.DIVERGENCE_DETECTED:
            latest_divergence = event
            break

    problem_event: Optional[Dict[str, Any]] = None
    reason = None

    recent_non_health = [
        event
        for event in events[-8:]
        if event.get("event_type") != EventType.HEALTH_SCORE_UPDATED
    ]
    recent_retries = [
        event
        for event in recent_non_health
        if event.get("event_type") == EventType.RETRY_ENTERED
    ]
    if len(recent_retries) >= 2:
        problem_event = recent_retries[0]
        reason = "retry_cluster"

    latest_health = next(
        (
            event
            for event in reversed(events)
            if event.get("event_type") == EventType.HEALTH_SCORE_UPDATED
        ),
        None,
    )
    if latest_health and isinstance(
        ((latest_health.get("details") or {}).get("slope")), int
    ):
        if int((latest_health.get("details") or {}).get("slope") or 0) <= -20:
            problem_event = latest_health
            reason = "health_drop"

    latest_validation = next(
        (
            event
            for event in reversed(recent_non_health)
            if event.get("event_type") == EventType.VALIDATION_RESULT
        ),
        None,
    )
    if latest_validation:
        validation_status = str(
            ((latest_validation.get("details") or {}).get("status") or "")
        ).lower()
        prior_success = any(
            str(((event.get("details") or {}).get("status") or "")).lower()
            in {"accepted", "warning"}
            for event in recent_non_health
            if event is not latest_validation
            and event.get("event_type") == EventType.VALIDATION_RESULT
        )
        if prior_success and validation_status in {
            "warning",
            "repair_required",
            "rejected",
        }:
            problem_event = latest_validation
            reason = "validation_regression"

    if not problem_event or not reason:
        return None

    last_known_good_event = None
    problem_index = next(
        (index for index, event in enumerate(events) if event is problem_event),
        len(events) - 1,
    )
    for candidate in reversed(events[:problem_index]):
        if candidate.get("event_type") in {
            EventType.STEP_FINISHED,
            EventType.VALIDATION_RESULT,
            EventType.CHECKPOINT_SAVED,
            EventType.PHASE_FINISHED,
        }:
            candidate_details = candidate.get("details") or {}
            status = str(candidate_details.get("status") or "").lower()
            if (
                candidate.get("event_type") == EventType.STEP_FINISHED
                and status != "success"
            ):
                continue
            if candidate.get(
                "event_type"
            ) == EventType.VALIDATION_RESULT and status not in {
                "accepted",
                "warning",
            }:
                continue
            last_known_good_event = candidate
            break

    problem_event_id = problem_event.get("event_id")
    if latest_divergence and (
        (latest_divergence.get("details") or {}).get("problem_event_id")
        == problem_event_id
    ):
        return None

    return append_orchestration_event(
        project_dir=project_dir,
        session_id=session_id,
        task_id=task_id,
        event_type=EventType.DIVERGENCE_DETECTED,
        parent_event_id=parent_event_id,
        details={
            "reason": reason,
            "problem_event_id": problem_event_id,
            "last_known_good_event_id": (last_known_good_event or {}).get("event_id"),
            "problem_event_type": problem_event.get("event_type"),
            "problem_timestamp": problem_event.get("timestamp"),
        },
    )


def build_orchestration_state_snapshot(
    *,
    session_id: int,
    task_id: int,
    orchestration_state: OrchestrationState,
    checkpoint_name: Optional[str] = None,
    trigger: str,
    related_event_id: Optional[str] = None,
) -> Dict[str, Any]:
    validation_history = list(orchestration_state.validation_history or [])
    validation_verdicts = [
        {
            "stage": item.get("stage"),
            "status": item.get("status"),
            "profile": item.get("profile"),
        }
        for item in validation_history[-10:]
    ]
    retry_budget_remaining = max(
        0,
        MAX_STEP_ATTEMPTS
        + (1 if getattr(orchestration_state, "relaxed_mode", False) else 0)
        - len(getattr(orchestration_state, "debug_attempts", []) or []),
    )
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "session_id": session_id,
        "task_id": task_id,
        "intent_mode": getattr(orchestration_state, "intent_mode", "default"),
        "trigger": trigger,
        "checkpoint_name": checkpoint_name,
        "related_event_id": related_event_id,
        "status": orchestration_state.status.value,
        "plan_steps": list(orchestration_state.plan or []),
        "reasoning_artifact_present": bool(
            getattr(orchestration_state, "reasoning_artifact", None)
        ),
        "current_step_index": int(orchestration_state.current_step_index or 0),
        "retry_budget_remaining": retry_budget_remaining,
        "validation_verdicts": validation_verdicts,
        "files_touched": list(dict.fromkeys(orchestration_state.changed_files or [])),
        "prompt_byte_estimate": len(
            str(orchestration_state.task_description or "").encode("utf-8")
        )
        + len(str(orchestration_state.project_context or "").encode("utf-8")),
        "workspace_hash": _compute_workspace_hash(orchestration_state.project_dir),
        "completion_repair_attempts": int(
            getattr(orchestration_state, "completion_repair_attempts", 0) or 0
        ),
        "debug_repair_task_execution_ids": list(
            getattr(orchestration_state, "debug_repair_task_execution_ids", []) or []
        )[:20],
        "execution_recovery_attempts": int(
            getattr(orchestration_state, "execution_recovery_attempts", 0) or 0
        ),
        "execution_recovery_signature_hashes": list(
            getattr(orchestration_state, "execution_recovery_signature_hashes", [])
            or []
        )[:20],
    }


def write_checkpoint_state_snapshot(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
    checkpoint_payload: Dict[str, Any],
    trigger: str,
    related_event_id: Optional[str] = None,
) -> Dict[str, Any]:
    orchestration_state = checkpoint_payload.get("orchestration_state", {}) or {}
    context = checkpoint_payload.get("context", {}) or {}
    validation_history = list(orchestration_state.get("validation_history", []) or [])
    validation_verdicts = [
        {
            "stage": item.get("stage"),
            "status": item.get("status"),
            "profile": item.get("profile"),
        }
        for item in validation_history[-10:]
    ]
    retry_budget_remaining = max(
        0,
        MAX_STEP_ATTEMPTS
        + (1 if orchestration_state.get("relaxed_mode") else 0)
        - len(orchestration_state.get("debug_attempts", []) or []),
    )
    log_path = _orchestration_state_snapshot_log_path(project_dir, session_id, task_id)
    payload = {
        "timestamp": datetime.now(UTC).isoformat(),
        "session_id": session_id,
        "task_id": task_id,
        "trigger": trigger,
        "checkpoint_name": checkpoint_payload.get("checkpoint_name"),
        "related_event_id": related_event_id,
        "status": orchestration_state.get("status"),
        "plan_steps": list(orchestration_state.get("plan", []) or []),
        "reasoning_artifact_present": bool(
            orchestration_state.get("reasoning_artifact")
        ),
        "current_step_index": int(
            orchestration_state.get(
                "current_step_index", checkpoint_payload.get("current_step_index", 0)
            )
            or 0
        ),
        "retry_budget_remaining": retry_budget_remaining,
        "validation_verdicts": validation_verdicts,
        "files_touched": list(
            dict.fromkeys(orchestration_state.get("changed_files", []) or [])
        ),
        "prompt_byte_estimate": len(
            str(context.get("task_description", "")).encode("utf-8")
        )
        + len(str(context.get("project_context", "")).encode("utf-8")),
        "workspace_hash": _compute_workspace_hash(project_dir),
        "completion_repair_attempts": int(
            orchestration_state.get("completion_repair_attempts", 0) or 0
        ),
        "debug_repair_task_execution_ids": list(
            orchestration_state.get("debug_repair_task_execution_ids", []) or []
        )[:20],
        "snapshot_index": _safe_jsonl_length(log_path),
    }
    _append_jsonl_line(log_path, payload)
    return payload


def write_orchestration_state_snapshot(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
    orchestration_state: OrchestrationState,
    checkpoint_name: Optional[str] = None,
    trigger: str,
    related_event_id: Optional[str] = None,
    project_id: Optional[int] = None,
) -> Dict[str, Any]:
    # Identity comes from the caller, else from the OrchestrationState the
    # snapshot is built from; it is never derived from ``project_dir``.
    # Every caller passes ``orchestration_state.project_dir`` (a bare path) for
    # the legacy root, so identity and the relocated root are inherited from the
    # state's own already-resolved location rather than re-resolved here.
    project_dir = control_state_location_for(project_dir, orchestration_state)
    if project_id is not None:
        project_dir = project_dir.with_project_id(project_id)
    log_path = _orchestration_state_snapshot_log_path(project_dir, session_id, task_id)
    read_paths = _state_snapshot_read_paths(project_dir, session_id, task_id)
    payload = build_orchestration_state_snapshot(
        session_id=session_id,
        task_id=task_id,
        orchestration_state=orchestration_state,
        checkpoint_name=checkpoint_name,
        trigger=trigger,
        related_event_id=related_event_id,
    )
    # Indices stay monotonic across the relocation cutover: a session/task that
    # already has legacy snapshots continues counting from where it left off.
    payload["snapshot_index"] = sum(_safe_jsonl_length(path) for path in read_paths)
    _append_jsonl_line(log_path, payload)
    return payload


def append_orchestration_event(
    *,
    project_dir: Any,
    session_id: int,
    task_id: int,
    event_type: str,
    details: Optional[Dict[str, Any]] = None,
    parent_event_id: Optional[str] = None,
    phase: Optional[str] = None,
    coordinator: Optional[str] = None,
    project_id: Optional[int] = None,
    event_id: Optional[str] = None,
) -> Dict[str, Any]:
    # ``project_dir`` may already be a ControlStateLocation carrying identity;
    # an explicit ``project_id`` only fills in when it does not.
    project_dir = coerce_control_state_location(project_dir, project_id=project_id)
    event_details = dict(details or {})
    from app.services.orchestration.invocation_provenance import (
        attach_invocation_provenance,
    )

    event_details = attach_invocation_provenance(event_details)
    payload: Dict[str, Any] = {
        "event_id": str(event_id or uuid.uuid4()),
        "timestamp": datetime.now(UTC).isoformat(),
        "event_type": event_type,
        "session_id": session_id,
        "task_id": task_id,
        "parent_event_id": parent_event_id,
        "details": event_details,
    }
    if phase is not None:
        payload["phase"] = phase
    if coordinator is not None:
        payload["coordinator"] = coordinator
    log_path = _orchestration_event_log_path(project_dir, session_id, task_id)
    _append_jsonl_line(log_path, payload)
    try:
        from app.services.session.orchestration_event_bus import (
            orchestration_event_bus,
        )

        orchestration_event_bus.publish(payload)
    except Exception:
        pass
    suppress_health_update_for = {
        EventType.HEALTH_SCORE_UPDATED,
        EventType.TASK_QUEUED,
        EventType.WAITING_FOR_INPUT,
    }
    if event_type not in suppress_health_update_for:
        try:
            _append_health_score_update(
                project_dir=project_dir,
                session_id=session_id,
                task_id=task_id,
            )
        except Exception:
            pass
    return payload


def _verification_evidence_name(
    session_id: int, task_id: int, task_execution_id: Optional[int]
) -> str:
    execution = "unknown" if task_execution_id is None else int(task_execution_id)
    return (
        f"verification_session_{int(session_id)}_task_{int(task_id)}_"
        f"execution_{execution}.jsonl"
    )


def _verification_records(
    db: Session,
    runtime_root: Path,
    *,
    project_id: int,
    session_id: int,
    task_id: int,
    task_execution_id: int,
) -> list[Dict[str, Any]]:
    """The retained verification records of one attempt, newest first."""

    events_dir = control_state_family_dir(
        project_control_state_location(runtime_root, project_id, db=db),
        FAMILY_EVENTS,
        project_id=project_id,
    )
    path = events_dir / _verification_evidence_name(
        session_id, task_id, task_execution_id
    )
    if not path.is_file():
        return []
    records = []
    for line in reversed(path.read_text(encoding="utf-8").splitlines()):
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def last_failing_tests(
    db: Session, execution: TaskExecution
) -> Optional[Dict[str, Any]]:
    """The tests that failed in the last check of an attempt, as recorded.

    ``check_passed_before`` is true only when the same check was observed to
    pass on the project without the change. Why they fail is not judged here.
    """

    from app.services.workspace.system_settings import get_effective_runtime_root

    task = db.get(Task, execution.task_id)
    if task is None:
        return None
    records = _verification_records(
        db,
        get_effective_runtime_root(db),
        project_id=task.project_id,
        session_id=execution.session_id,
        task_id=execution.task_id,
        task_execution_id=execution.id,
    )
    # Other stages run on the original project, not on the changed files.
    last = next(
        (r for r in records if r.get("verification_stage") in {None, "completion"}),
        None,
    )
    if last is None or last.get("verification_status") != "failed":
        return None
    failing = (last.get("repair_progress") or {}).get("failing")
    if not failing:
        return None
    relation = (last.get("baseline_comparison") or {}).get("relation")
    return {
        "tests": list(failing),
        "check_passed_before": relation == "baseline_passed",
    }


def latest_contained_execution(
    db: Session, *, executions: int = 5
) -> Optional[Dict[str, Any]]:
    """The newest retained Sandbox run among the latest TaskExecutions, if any."""

    from app.services.workspace.system_settings import get_effective_runtime_root

    runtime_root = get_effective_runtime_root(db)
    rows = (
        db.query(
            TaskExecution.id,
            TaskExecution.session_id,
            TaskExecution.task_id,
            Task.project_id,
        )
        .join(Task, Task.id == TaskExecution.task_id)
        .order_by(TaskExecution.id.desc())
        .limit(executions)
    )
    for execution_id, session_id, task_id, project_id in rows:
        for record in _verification_records(
            db,
            runtime_root,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            task_execution_id=execution_id,
        ):
            if record.get("execution_kind") == "host_sandbox":
                return {
                    "task_execution_id": execution_id,
                    "observed_at": record.get("ended_at"),
                    "command_execution_status": record.get("command_execution_status"),
                    "process_exit_code": record.get("process_exit_code"),
                }
    return None


def append_verification_execution_evidence(
    *,
    project_dir: Any,
    project_id: Optional[int],
    session_id: int,
    task_id: int,
    task_execution_id: Optional[int],
    evidence: Dict[str, Any],
) -> str:
    """Append one redacted verification record to private durable control state."""

    location = coerce_control_state_location(project_dir, project_id=project_id)
    events_dir = control_state_family_dir(
        location, FAMILY_EVENTS, project_id=project_id
    )
    events_dir.mkdir(parents=True, exist_ok=True)
    path = events_dir / _verification_evidence_name(
        session_id, task_id, task_execution_id
    )
    payload = dict(evidence)
    payload.setdefault("project_id", project_id)
    payload.setdefault("session_id", int(session_id))
    payload.setdefault("task_id", int(task_id))
    payload.setdefault("task_execution_id", task_execution_id)
    from app.services.orchestration.invocation_provenance import (
        attach_invocation_provenance,
    )

    payload = attach_invocation_provenance(payload)
    from app.services.orchestration.diagnostics.outcome_observability import (
        redact_observed_text,
    )

    for field_name in ("command", "declared_command"):
        if not isinstance(payload.get(field_name), str):
            continue
        raw_value = payload[field_name]
        payload.setdefault(
            f"{field_name}_sha256",
            hashlib.sha256(raw_value.encode("utf-8", errors="replace")).hexdigest(),
        )
        try:
            safe_value = redact_observed_text(raw_value)
        except Exception:
            safe_value = ""
            payload["capture_error"] = payload.get("capture_error") or (
                "command_redaction_failed"
            )
        safe_bytes = safe_value.encode("utf-8", errors="replace")
        was_redacted = safe_value != raw_value
        was_truncated = len(safe_bytes) > _PRIVATE_VERIFICATION_COMMAND_MAX_BYTES
        payload[field_name] = safe_bytes[
            :_PRIVATE_VERIFICATION_COMMAND_MAX_BYTES
        ].decode("utf-8", errors="ignore")
        payload[f"{field_name}_redacted"] = bool(
            payload.get(f"{field_name}_redacted") or was_redacted
        )
        payload[f"{field_name}_truncated"] = bool(
            payload.get(f"{field_name}_truncated") or was_truncated
        )
    if isinstance(payload.get("bounded_output"), str):
        try:
            safe_output = redact_observed_text(payload["bounded_output"])
            safe_output_bytes = safe_output.encode("utf-8", errors="replace")
            output_was_truncated = len(safe_output_bytes) > (
                _PRIVATE_VERIFICATION_OUTPUT_MAX_BYTES
            )
            payload["bounded_output"] = safe_output_bytes[
                :_PRIVATE_VERIFICATION_OUTPUT_MAX_BYTES
            ].decode("utf-8", errors="ignore")
            payload["output_truncated"] = bool(
                payload.get("output_truncated") or output_was_truncated
            )
        except Exception:
            payload["bounded_output"] = None
            payload["capture_error"] = payload.get("capture_error") or (
                "output_redaction_failed"
            )
    line = (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor: Optional[int] = None
    try:
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        from app.services.workspace.file_lock import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX)
        view = memoryview(line)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("verification evidence write returned no bytes")
            view = view[written:]
        os.fsync(descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except Exception as exc:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise VerificationEvidencePersistenceError(
            "Could not persist verification evidence in control state"
        ) from exc
    else:
        os.close(descriptor)
    return path.name


def attach_failure_envelope(
    details: Optional[Dict[str, Any]],
    envelope: Optional[FailureEnvelope],
) -> Dict[str, Any]:
    payload = dict(details or {})
    if envelope is not None:
        payload["failure_envelope"] = envelope.to_dict()
    return payload


def set_session_alert(
    session: Optional[SessionModel],
    level: Optional[str] = None,
    message: Optional[str] = None,
) -> None:
    if not session:
        return
    session.last_alert_level = level
    session.last_alert_message = message
    session.last_alert_at = datetime.now(UTC) if message else None


def serialize_step_result(step_result: StepResult) -> Dict[str, Any]:
    return {
        "step_number": step_result.step_number,
        "status": step_result.status,
        "output": step_result.output,
        "verification_output": step_result.verification_output,
        "files_changed": step_result.files_changed,
        "created_files": step_result.created_files,
        "task_execution_id": step_result.task_execution_id,
        "workspace_identity": step_result.workspace_identity,
        "accepted_plan_identity": step_result.accepted_plan_identity,
        "error_message": step_result.error_message,
        "attempt": step_result.attempt,
        "baseline_comparison": step_result.baseline_comparison,
    }


def restore_step_result(data: Dict[str, Any]) -> StepResult:
    return StepResult(
        step_number=data.get("step_number", 0),
        status=data.get("status", "failed"),
        output=data.get("output", ""),
        verification_output=data.get("verification_output", ""),
        files_changed=data.get("files_changed", []) or [],
        created_files=data.get("created_files", []) or [],
        task_execution_id=data.get("task_execution_id"),
        workspace_identity=data.get("workspace_identity"),
        accepted_plan_identity=data.get("accepted_plan_identity"),
        error_message=data.get("error_message", ""),
        attempt=data.get("attempt", 1),
        baseline_comparison=data.get("baseline_comparison"),
    )


def save_orchestration_checkpoint(
    db: Session,
    session_id: int,
    task_id: int,
    prompt: str,
    orchestration_state: OrchestrationState,
    checkpoint_name: str = "autosave_latest",
) -> None:
    checkpoint_service = CheckpointService(db)
    checkpoint_service.save_checkpoint(
        session_id=session_id,
        checkpoint_name=checkpoint_name,
        context_data={
            "task_id": task_id,
            "task_description": prompt,
            "project_name": orchestration_state.project_name,
            "project_context": orchestration_state.project_context,
            "task_subfolder": orchestration_state.task_subfolder,
            "workspace_path_override": (
                str(orchestration_state._workspace_path_override)
                if orchestration_state._workspace_path_override
                else None
            ),
        },
        orchestration_state={
            "status": orchestration_state.status.value,
            "intent_mode": getattr(orchestration_state, "intent_mode", "default"),
            "plan": orchestration_state.plan,
            "reasoning_artifact": orchestration_state.reasoning_artifact,
            "current_step_index": orchestration_state.current_step_index,
            "debug_attempts": orchestration_state.debug_attempts,
            "changed_files": orchestration_state.changed_files,
            "validation_history": orchestration_state.validation_history,
            "phase_history": orchestration_state.phase_history,
            "last_plan_validation": orchestration_state.last_plan_validation,
            "last_completion_validation": orchestration_state.last_completion_validation,
            "relaxed_mode": orchestration_state.relaxed_mode,
            "completion_repair_attempts": orchestration_state.completion_repair_attempts,
            "debug_repair_task_execution_ids": (
                orchestration_state.debug_repair_task_execution_ids
            ),
            "execution_recovery_attempts": int(
                getattr(orchestration_state, "execution_recovery_attempts", 0) or 0
            ),
            "execution_recovery_signature_hashes": list(
                getattr(orchestration_state, "execution_recovery_signature_hashes", [])
                or []
            ),
            "execution_results": [
                serialize_step_result(r) for r in orchestration_state.execution_results
            ],
        },
        current_step_index=orchestration_state.current_step_index,
        step_results=[
            serialize_step_result(r) for r in orchestration_state.execution_results
        ],
    )
    try:
        event = append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.CHECKPOINT_SAVED,
            details={
                "checkpoint_name": checkpoint_name,
                "current_step_index": orchestration_state.current_step_index,
                "status": orchestration_state.status.value,
            },
        )
        write_orchestration_state_snapshot(
            project_dir=orchestration_state.project_dir,
            session_id=session_id,
            task_id=task_id,
            orchestration_state=orchestration_state,
            checkpoint_name=checkpoint_name,
            trigger="checkpoint_saved",
            related_event_id=event.get("event_id"),
        )
    except Exception as exc:
        logger.warning(
            "[ORCHESTRATION] CHECKPOINT_SAVED event/snapshot write failed — "
            "checkpoint %r is saved but absent from replay journal: %s",
            checkpoint_name,
            exc,
        )


TASK_ACCEPTANCE_EVIDENCE_SCHEMA = "task_acceptance_evidence/v1"
_ACCEPTANCE_EVIDENCE_TEXT_LIMIT = 500
_ACCEPTANCE_EVIDENCE_ITEM_LIMIT = 20
_ACCEPTANCE_OUTPUT_KEYS = (
    "scope",
    "chars",
    "bytes",
    "sha256",
    "retained_chars",
    "truncated",
)


def _bounded_evidence_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value)[:_ACCEPTANCE_EVIDENCE_TEXT_LIMIT]


def _task_acceptance_evidence(
    verdict_payload: Dict[str, Any],
    *,
    session_id: int,
    task_id: int,
    task_execution_id: Optional[int],
) -> Optional[Dict[str, Any]]:
    """Bounded, versioned projection of the verdict's acceptance result.

    Never carries command output (metadata only) or the resolved interpreter
    path (``executed_command`` stays in the checkpoint's raw acceptance
    result).  ``task_execution_id`` is the caller's attempt context; None
    means the caller supplied none.
    """
    acceptance = (verdict_payload.get("details") or {}).get(
        "task_acceptance_verification"
    )
    if not isinstance(acceptance, dict):
        return None
    results = [r for r in acceptance.get("results") or [] if isinstance(r, dict)]
    refused = [r for r in acceptance.get("refused") or [] if isinstance(r, dict)]
    projected: List[Dict[str, Any]] = []
    for result in results[:_ACCEPTANCE_EVIDENCE_ITEM_LIMIT]:
        item: Dict[str, Any] = {
            "command": _bounded_evidence_text(result.get("command")),
            # Results exist only for admitted commands; refusals are below.
            "admitted": True,
            "executed": bool(result.get("executed")),
            "outcome": _bounded_evidence_text(result.get("outcome")),
            "returncode": result.get("returncode"),
        }
        for key in ("covered_by", "infrastructure_failure"):
            if key in result:
                item[key] = _bounded_evidence_text(result[key])
        output = result.get("output")
        if isinstance(output, dict):
            item["output"] = {key: output.get(key) for key in _ACCEPTANCE_OUTPUT_KEYS}
        projected.append(item)
    projection = {
        "schema": TASK_ACCEPTANCE_EVIDENCE_SCHEMA,
        "session_id": session_id,
        "task_id": task_id,
        "task_execution_id": task_execution_id,
        "verdict_stage": verdict_payload.get("stage"),
        "verdict_status": verdict_payload.get("status"),
        "recorded_at": datetime.now(UTC).isoformat(),
        "section_found": bool(acceptance.get("section_found")),
        "admitted_count": len(acceptance.get("admitted") or []),
        "refused_count": len(refused),
        "results": projected,
        "results_omitted": max(0, len(results) - _ACCEPTANCE_EVIDENCE_ITEM_LIMIT),
        "refused": [
            {
                "command": _bounded_evidence_text(r.get("command")),
                "reason": _bounded_evidence_text(r.get("reason")),
            }
            for r in refused[:_ACCEPTANCE_EVIDENCE_ITEM_LIMIT]
        ],
    }
    if acceptance.get("required"):
        projection["required"] = True
        projection["contract_kind"] = "independent"
        integrity = acceptance.get("integrity")
        if isinstance(integrity, dict):
            projection["integrity"] = {
                "status": _bounded_evidence_text(integrity.get("status")),
                "paths": [
                    {
                        "path": _bounded_evidence_text(item.get("path")),
                        "baseline_sha256": _bounded_evidence_text(
                            item.get("baseline_sha256")
                        ),
                        "candidate_sha256": _bounded_evidence_text(
                            item.get("candidate_sha256")
                        ),
                    }
                    for item in (integrity.get("paths") or [])[
                        :_ACCEPTANCE_EVIDENCE_ITEM_LIMIT
                    ]
                    if isinstance(item, dict)
                ],
                "failures": [
                    {
                        key: _bounded_evidence_text(item.get(key))
                        for key in ("code", "path", "command")
                        if key in item
                    }
                    for item in (integrity.get("failures") or [])[
                        :_ACCEPTANCE_EVIDENCE_ITEM_LIMIT
                    ]
                    if isinstance(item, dict)
                ],
            }
    return projection


def record_validation_verdict(
    db: Session,
    session_id: int,
    task_id: int,
    orchestration_state: OrchestrationState,
    verdict: ValidationVerdict,
    *,
    step_number: Optional[int] = None,
    parent_event_id: Optional[str] = None,
    task_execution_id: Optional[int] = None,
) -> None:
    verdict_payload = verdict.to_dict()
    acceptance_evidence = _task_acceptance_evidence(
        verdict_payload,
        session_id=session_id,
        task_id=task_id,
        task_execution_id=task_execution_id,
    )
    if acceptance_evidence is not None:
        # to_dict() copies details, so the shared verdict is never stamped.
        verdict_payload["details"]["task_acceptance_evidence"] = acceptance_evidence
    if verdict.stage == "task_completion" and task_execution_id is not None:
        # Publication asks which attempt this verdict judged.
        verdict_payload["task_execution_id"] = task_execution_id
    checkpoint_type = f"validation_{verdict.stage}"
    state_snapshot = json.dumps(verdict_payload)
    db.add(
        TaskCheckpoint(
            task_id=task_id,
            session_id=session_id,
            checkpoint_type=checkpoint_type,
            step_number=step_number,
            description=f"{verdict.stage}:{verdict.status}",
            state_snapshot=state_snapshot,
        )
    )
    orchestration_state.validation_history.append(verdict_payload)
    event_details: Dict[str, Any] = {
        "stage": verdict.stage,
        "status": verdict.status,
        "profile": verdict.profile,
        "step_number": step_number,
        "reasons": verdict.reasons[:10],
        "confidence": verdict.confidence,
    }
    if acceptance_evidence is not None:
        # The journal is appended before the caller commits the checkpoint, so
        # this projection is never itself proof of a committed verdict; the
        # digest identifies the authoritative checkpoint row if it committed.
        event_details["task_acceptance_evidence"] = {
            **acceptance_evidence,
            "checkpoint_ref": {
                "authority": "task_checkpoint",
                "checkpoint_type": checkpoint_type,
                "state_snapshot_sha256": hashlib.sha256(
                    state_snapshot.encode("utf-8")
                ).hexdigest(),
                "projected_before_commit": True,
            },
        }
    try:
        event = append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.VALIDATION_RESULT,
            parent_event_id=parent_event_id,
            details=event_details,
        )
        write_orchestration_state_snapshot(
            project_dir=orchestration_state.project_dir,
            session_id=session_id,
            task_id=task_id,
            orchestration_state=orchestration_state,
            trigger=f"validation_{verdict.stage}",
            related_event_id=event.get("event_id"),
        )
    except Exception as exc:
        logger.warning(
            "[ORCHESTRATION] VALIDATION_RESULT event/snapshot write failed — "
            "verdict stage=%r status=%r absent from replay journal: %s",
            verdict.stage,
            verdict.status,
            exc,
        )
    if verdict.stage == "plan":
        orchestration_state.last_plan_validation = verdict_payload
    elif verdict.stage == "task_completion":
        orchestration_state.last_completion_validation = verdict_payload


def read_orchestration_events(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    event_type_filter: Optional[str] = None,
    project_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Read the append-only event journal for a session/task pair.

    Returns events in chronological order.  Pass ``event_type_filter`` to
    restrict results to a single event type.
    """
    events: List[Dict[str, Any]] = []
    for log_path in _event_journal_read_paths(
        project_dir, session_id, task_id, project_id=project_id
    ):
        if not log_path.exists():
            continue
        try:
            with log_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        event_type_filter
                        and event.get("event_type") != event_type_filter
                    ):
                        continue
                    events.append(event)
        except OSError:
            pass

    return events


def read_legacy_orchestration_events(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Historical project-root journal only.

    Used by the candidate-root probes that decide *which* legacy root holds a
    task's history: the relocated journal is identity-keyed and therefore the
    same for every candidate, so probing with the combined reader would always
    select the first candidate and hide history under the others.
    """
    legacy_root = coerce_control_state_location(
        project_dir, project_id=project_id
    ).legacy_root
    return read_orchestration_events(legacy_root, session_id, task_id)


def record_task_scope_authority(
    db: Session,
    *,
    project: Any,
    task: Any,
    task_execution: TaskExecution,
    project_root: Path,
    workspace: Path,
):
    """Fix the scope of a running attempt without a Plan, once.

    Called after the workspace is prepared and before anything changes it. The
    caller commits.
    """

    from app.services.orchestration.validation.path_authority import PathGrantError
    from app.services.orchestration.validation.task_scope_authority import (
        CHECKPOINT_TYPE,
        build_task_scope_authority,
    )

    if (
        task_execution.task_id != task.id
        or task.project_id != project.id
        or task_execution.status != TaskStatus.RUNNING
    ):
        raise PathGrantError(
            "authority_execution_context_mismatch",
            "a Task scope belongs to a running attempt of this Task and project",
        )
    if _task_scope_records(db, task_execution):
        raise PathGrantError(
            "task_scope_already_recorded", "this attempt already has a Task scope"
        )
    authority = build_task_scope_authority(
        project_id=project.id,
        task_id=task.id,
        session_id=task_execution.session_id,
        task_execution_id=task_execution.id,
        description=str(task.description or ""),
        project_root=project_root,
        workspace=workspace,
    )
    db.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=task_execution.session_id,
            checkpoint_type=CHECKPOINT_TYPE,
            description=f"task_scope:execution:{task_execution.id}",
            state_snapshot=json.dumps(authority.to_dict()),
        )
    )
    db.flush()
    return authority


def _task_scope_records(db: Session, task_execution: TaskExecution) -> list[Any]:
    """This attempt's own scope records."""

    return [
        scope
        for scope in _task_scopes(
            db, task_id=task_execution.task_id, session_id=task_execution.session_id
        )
        if scope.task_execution_id == task_execution.id
    ]


def _task_scopes(db: Session, *, task_id: int, session_id: int) -> list[Any]:
    """The Task scopes recorded in one Session; an unreadable one refuses."""

    from app.services.orchestration.validation.path_authority import PathAuthorityError
    from app.services.orchestration.validation.task_scope_authority import (
        CHECKPOINT_TYPE,
        TaskScopeAuthority,
    )

    found = []
    for (snapshot,) in db.query(TaskCheckpoint.state_snapshot).filter(
        TaskCheckpoint.task_id == task_id,
        TaskCheckpoint.session_id == session_id,
        TaskCheckpoint.checkpoint_type == CHECKPOINT_TYPE,
    ):
        try:
            authority = TaskScopeAuthority.from_dict(json.loads(snapshot or ""))
        except ValueError as exc:
            raise PathAuthorityError(
                "authority_record_invalid", "Task scope record is not valid JSON"
            ) from exc
        found.append(authority)
    return found


def load_task_scope_authority(
    db: Session, *, task_execution: TaskExecution, workspace_identity: str | None
):
    """The scope recorded for exactly this attempt, or None if it has none."""

    from app.services.orchestration.validation.path_authority import PathAuthorityError

    found = _task_scope_records(db, task_execution)
    if not found:
        return None
    if len(found) != 1:
        raise PathAuthorityError(
            "authority_ambiguous", "this attempt has more than one Task scope"
        )
    authority = found[0]
    project_id = (
        db.query(Task.project_id).filter(Task.id == task_execution.task_id).scalar()
    )
    if (authority.project_id, authority.task_id, authority.session_id) != (
        project_id,
        task_execution.task_id,
        task_execution.session_id,
    ):
        raise PathAuthorityError(
            "authority_execution_context_mismatch",
            "Task scope belongs to another project, Task or Session",
        )
    if authority.workspace_identity != workspace_identity:
        raise PathAuthorityError(
            "authority_workspace_mismatch",
            "Task scope belongs to a different workspace",
        )
    return authority


def load_accepted_path_authority(
    db: Session,
    *,
    task_id: int,
    session_id: int,
    task_execution_id: int | None,
    plan: Any,
    workspace_identity: str | None,
):
    """Load the one accepted authority bound to a task's accepted Plan.

    ``TaskCheckpoint`` is the existing durable validation-verdict record.  A
    validation checkpoint is selected by the execution task/session lineage
    and then by the canonical identity of the Plan entering Execution; no
    unfenced ``latest`` record is authoritative.  Identical duplicate writes
    are harmless, but conflicting records fail closed.

    P46C-01-C5: the Plan identity names content, not an attempt, so an earlier
    attempt may have accepted the same Plan.  ``workspace_identity`` is the
    attempt's own Runtime Workspace (``tasks/<project>/<TaskExecution>``) and
    is applied before the conflict check: another attempt's authority neither
    conflicts with nor substitutes for this attempt's.  Without a workspace,
    every record of the Plan is compared.

    An attempt without a Plan has the scope recorded for it instead
    (``TaskScopeAuthority``), never one that was granted to a Plan.
    """

    from app.services.orchestration.validation.accepted_path_authority import (
        ACCEPTED_PLAN_STATUSES,
        accepted_path_authority_from_verdict,
        accepted_plan_identity,
    )
    from app.services.orchestration.validation.path_authority import PathAuthorityError

    if task_execution_id is not None:
        execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == task_execution_id)
            .one_or_none()
        )
        if (
            execution is None
            or execution.task_id != task_id
            or execution.session_id != session_id
        ):
            raise PathAuthorityError(
                "authority_execution_context_mismatch",
                "TaskExecution is not bound to the requested task/session",
            )
        if not plan:
            task_scope = load_task_scope_authority(
                db, task_execution=execution, workspace_identity=workspace_identity
            )
            if task_scope is not None:
                return task_scope

    try:
        expected_plan_identity = accepted_plan_identity(plan)
    except PathAuthorityError:
        raise
    except Exception as exc:
        raise PathAuthorityError(
            "accepted_plan_identity_invalid",
            f"executing Plan identity could not be computed: {exc}",
        ) from exc

    checkpoints = (
        db.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == task_id,
            TaskCheckpoint.session_id == session_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .order_by(TaskCheckpoint.id.asc())
        .all()
    )
    if not checkpoints:
        raise PathAuthorityError(
            "authority_record_missing",
            "no validation_plan checkpoint exists for this task/session",
        )

    matching: list[Any] = []
    for checkpoint in checkpoints:
        try:
            verdict = json.loads(checkpoint.state_snapshot or "")
        except (TypeError, ValueError) as exc:
            raise PathAuthorityError(
                "authority_record_invalid",
                f"validation_plan checkpoint {checkpoint.id} is not valid JSON",
            ) from exc
        if not isinstance(verdict, dict):
            raise PathAuthorityError(
                "authority_record_invalid",
                f"validation_plan checkpoint {checkpoint.id} is not a mapping",
            )
        if verdict.get("status") not in ACCEPTED_PLAN_STATUSES:
            continue
        try:
            authority = accepted_path_authority_from_verdict(verdict)
        except PathAuthorityError as exc:
            error_code = (
                exc.code
                if exc.code == "authority_identity_mismatch"
                else "authority_record_invalid"
            )
            raise PathAuthorityError(
                error_code,
                f"validation_plan checkpoint {checkpoint.id} contains invalid authority: {exc}",
            ) from exc
        if authority is None:
            raise PathAuthorityError(
                "authority_record_invalid",
                f"accepted validation_plan checkpoint {checkpoint.id} has no authority",
            )
        if authority.accepted_plan_identity == expected_plan_identity:
            matching.append(authority)

    if not matching:
        raise PathAuthorityError(
            "authority_plan_identity_mismatch",
            "no accepted authority matches the Plan entering Execution",
        )
    if workspace_identity is not None:
        matching = [
            authority
            for authority in matching
            if authority.workspace_identity == str(workspace_identity)
        ]
        if not matching:
            raise PathAuthorityError(
                "authority_workspace_mismatch",
                "accepted authority belongs to a different logical workspace",
            )

    payloads = {
        json.dumps(authority.to_dict(), sort_keys=True, separators=(",", ":"))
        for authority in matching
    }
    if len(payloads) != 1:
        raise PathAuthorityError(
            "authority_ambiguous",
            "multiple accepted authorities match the executing Plan",
        )

    return matching[0]


def recorded_original_hashes(
    db: Session, *, task_id: int, session_id: int, workspace_identity: str
) -> dict[str, str]:
    """SHA-256 of the files one attempt's accepted Plans or Task scope started from.

    Evidence of what the project held then, and no authority: ``workspace_identity``
    names the attempt, and each of its Plans was made for the same project files.
    """

    from app.services.orchestration.validation.accepted_path_authority import (
        ACCEPTED_PLAN_STATUSES,
        accepted_path_authority_from_verdict,
    )

    hashes: dict[str, str] = {}
    for (snapshot,) in (
        db.query(TaskCheckpoint.state_snapshot)
        .filter(
            TaskCheckpoint.task_id == task_id,
            TaskCheckpoint.session_id == session_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .order_by(TaskCheckpoint.id.asc())
    ):
        verdict = json.loads(snapshot or "{}")
        if verdict.get("status") not in ACCEPTED_PLAN_STATUSES:
            continue
        authority = accepted_path_authority_from_verdict(verdict)
        if authority and authority.workspace_identity == workspace_identity:
            hashes.update(
                (grant.path.value, grant.baseline_content_hash)
                for grant in authority.grants
                if grant.baseline_content_hash
            )
    for scope in _task_scopes(db, task_id=task_id, session_id=session_id):
        if scope.workspace_identity == workspace_identity:
            hashes.update(
                (grant.path.value, grant.baseline_content_hash)
                for grant in scope.grants
                if grant.baseline_content_hash
            )
    return hashes


def load_accepted_path_authority_for_execution(
    db: Session,
    *,
    task_id: int,
    session_id: int,
    task_execution_id: int | None,
    plan: Any,
    workspace_identity: str,
):
    """Compatibility name for the Execution consumer of the generic loader."""

    return load_accepted_path_authority(
        db,
        task_id=task_id,
        session_id=session_id,
        task_execution_id=task_execution_id,
        plan=plan,
        workspace_identity=workspace_identity,
    )


def find_latest_orchestration_event(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    event_types: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    events = read_orchestration_events(project_dir, session_id, task_id)
    for event in reversed(events):
        if event_types and event.get("event_type") not in event_types:
            continue
        return event
    return None


def read_orchestration_state_snapshots(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    snapshots: List[Dict[str, Any]] = []
    for log_path in _state_snapshot_read_paths(
        project_dir, session_id, task_id, project_id=project_id
    ):
        if not log_path.exists():
            continue
        try:
            with log_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        snapshots.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass
    return snapshots


def read_legacy_orchestration_state_snapshots(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    project_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Historical project-root snapshot journal only; see the events twin."""
    legacy_root = coerce_control_state_location(
        project_dir, project_id=project_id
    ).legacy_root
    return read_orchestration_state_snapshots(legacy_root, session_id, task_id)


def diff_orchestration_state_snapshots(
    project_dir: Any,
    session_id: int,
    task_id: int,
    *,
    from_checkpoint: Optional[int] = None,
    to_checkpoint: Optional[int] = None,
    project_id: Optional[int] = None,
) -> Dict[str, Any]:
    snapshots = read_orchestration_state_snapshots(
        project_dir, session_id, task_id, project_id=project_id
    )
    if not snapshots:
        raise ValueError("No orchestration state snapshots found")
    if to_checkpoint is None:
        to_checkpoint = len(snapshots) - 1
    if from_checkpoint is None:
        from_checkpoint = max(0, to_checkpoint - 1)
    if from_checkpoint < 0 or to_checkpoint < 0:
        raise ValueError("Checkpoint indexes must be non-negative")
    if from_checkpoint >= len(snapshots) or to_checkpoint >= len(snapshots):
        raise ValueError("Checkpoint index is out of range")

    start = snapshots[from_checkpoint]
    end = snapshots[to_checkpoint]
    start_plan = list(start.get("plan_steps") or [])
    end_plan = list(end.get("plan_steps") or [])
    start_files = set(start.get("files_touched") or [])
    end_files = set(end.get("files_touched") or [])
    start_validations = list(start.get("validation_verdicts") or [])
    end_validations = list(end.get("validation_verdicts") or [])

    return {
        "session_id": session_id,
        "task_id": task_id,
        "from_checkpoint": from_checkpoint,
        "to_checkpoint": to_checkpoint,
        "from_snapshot": start,
        "to_snapshot": end,
        "delta": {
            "current_step_index": {
                "from": start.get("current_step_index"),
                "to": end.get("current_step_index"),
                "change": (end.get("current_step_index") or 0)
                - (start.get("current_step_index") or 0),
            },
            "retry_budget_remaining": {
                "from": start.get("retry_budget_remaining"),
                "to": end.get("retry_budget_remaining"),
                "change": (end.get("retry_budget_remaining") or 0)
                - (start.get("retry_budget_remaining") or 0),
            },
            "completion_repair_attempts": {
                "from": start.get("completion_repair_attempts"),
                "to": end.get("completion_repair_attempts"),
                "change": (end.get("completion_repair_attempts") or 0)
                - (start.get("completion_repair_attempts") or 0),
            },
            "status": {
                "from": start.get("status"),
                "to": end.get("status"),
            },
            "plan_step_count": {
                "from": len(start_plan),
                "to": len(end_plan),
                "change": len(end_plan) - len(start_plan),
            },
            "validation_verdicts": {
                "from_count": len(start_validations),
                "to_count": len(end_validations),
                "new_entries": end_validations[len(start_validations) :],
            },
            "files_touched": {
                "from_count": len(start_files),
                "to_count": len(end_files),
                "added": sorted(end_files - start_files),
                "removed": sorted(start_files - end_files),
            },
            "prompt_byte_estimate": {
                "from": start.get("prompt_byte_estimate"),
                "to": end.get("prompt_byte_estimate"),
                "change": (end.get("prompt_byte_estimate") or 0)
                - (start.get("prompt_byte_estimate") or 0),
            },
            "workspace_hash_changed": start.get("workspace_hash")
            != end.get("workspace_hash"),
        },
    }


def record_live_log(
    db: Session,
    session_id: int,
    task_id: Optional[int],
    level: str,
    message: str,
    session_instance_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    task_execution_id: Optional[int] = None,
) -> None:
    from app.services.orchestration.invocation_provenance import (
        attach_invocation_provenance,
    )

    safe_metadata = attach_invocation_provenance(metadata or {})
    db.add(
        LogEntry(
            session_id=session_id,
            task_id=task_id,
            task_execution_id=task_execution_id,
            level=level,
            message=message,
            session_instance_id=session_instance_id,
            log_metadata=json.dumps(safe_metadata) if safe_metadata else None,
        )
    )
    db.commit()
