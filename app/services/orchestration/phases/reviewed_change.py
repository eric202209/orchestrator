"""Continue a Task from the change its reviewer sent back.

Request Changes keeps the reviewed Change Set, but the next attempt starts from
the project, where that change does not exist. Written again as a Plan it is
corrected like any other Plan: the model returns only the steps it changes, and
the merged Plan is grounded, validated and authorized against the project as
usual. Nothing of the earlier attempt's authority or verdicts is carried over.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.execution.type_check import errors_to_correct
from app.services.orchestration.phases.plan_target_refinement import (
    show_plan_targets,
)
from app.services.orchestration.phases.planning_correction import (
    request_plan_correction,
)
from app.services.orchestration.planning.planner import (
    PlanningRepairOutputContractViolation,
)
from app.services.orchestration.state.persistence import recorded_original_hashes
from app.services.orchestration.types import OrchestrationRunContext


@dataclass(frozen=True)
class ReviewedChange:
    task_execution_id: int
    steps: list[dict[str, Any]]
    problems: list[str]


def _text(path: Path) -> str | None:
    """The file as operations can reproduce it, or None."""

    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return None if "\r" in text or "\0" in text else text


def edit_operations(path: str, before: str, after: str) -> list[dict[str, Any]]:
    """Plan operations that turn ``before`` into ``after``, applied in order."""

    if before and after.startswith(before):
        added = after[len(before) :]
        return [{"op": "append_file", "path": path, "content": added}]
    lines, wanted = (text.splitlines(keepends=True) for text in (before, after))
    matcher = difflib.SequenceMatcher(None, lines, wanted, autojunk=False)
    operations: list[dict[str, Any]] = []
    shift = 0
    for tag, first, last, new_first, new_last in matcher.get_opcodes():
        if tag == "equal":
            continue
        start, end = first + shift, last + shift
        new = wanted[new_first:new_last]
        # The lines around it, until the place occurs only once.
        low, high, current = start, end, "".join(lines)
        while True:
            old = "".join(lines[low:high])
            if (old.strip() and current.count(old) == 1) or (
                low == 0 and high == len(lines)
            ):
                break
            low, high = max(0, low - 1), min(len(lines), high + 1)
        operations.append(
            {
                "op": "replace_in_file",
                "path": path,
                "old": old,
                "new": "".join([*lines[low:start], *new, *lines[end:high]]),
            }
        )
        lines[start:end] = new
        shift += len(new) - (last - first)
    return operations


def _steps(
    ctx: OrchestrationRunContext, change: dict, session_id: int
) -> list[dict[str, Any]] | None:
    """The reviewed change as a Plan for the project as it is now, or None."""

    from app.services.orchestration.validation.integrity import is_python_test_path

    project = Path(ctx.orchestration_state.project_dir)
    files = Path(str(change.get("artifact_path") or ""))
    original = recorded_original_hashes(
        ctx.db,
        task_id=ctx.task_id,
        session_id=session_id,
        workspace_identity=str(change.get("target_path") or ""),
    )
    steps: list[dict[str, Any]] = []

    def unchanged(path: str) -> bool:
        source = project / path
        return (
            path in original
            and source.is_file()
            and hashlib.sha256(source.read_bytes()).hexdigest() == original[path]
        )

    for path in change.get("deleted_files") or []:
        if not unchanged(path):
            return None
        steps.append({"ops": [{"op": "delete_file", "path": path}], "path": path})
    for path in change.get("added_files") or []:
        content = _text(files / path)
        if content is None or (project / path).exists():
            return None
        operation = {"op": "write_file", "path": path, "content": content}
        steps.append({"ops": [operation], "path": path})
    for path in change.get("modified_files") or []:
        before, after = _text(project / path), _text(files / path)
        if before is None or after is None or not unchanged(path):
            return None
        steps.append({"ops": edit_operations(path, before, after), "path": path})
    tests = [step["path"] for step in steps if is_python_test_path(step["path"], files)]
    tests = [path for path in tests if (files / path).is_file()]
    if not steps:
        return None
    return [
        *(
            {
                "description": f"The reviewed change of {step['path']}",
                "ops": step["ops"],
                "commands": [],
                "verification": None,
                "expected_files": (
                    [] if step["ops"][0]["op"] == "delete_file" else [step["path"]]
                ),
            }
            for step in steps
        ),
        *(
            {
                "description": "Run the tests of the change",
                "ops": [],
                "commands": [],
                "verification": f"python -m pytest -q {shlex.join(tests)}",
                "expected_files": [],
            }
            for _ in tests[:1]
        ),
    ]


def _unfinished(ctx: OrchestrationRunContext, execution_id: int) -> list[str]:
    """What an attempt that did not complete may have left out, and why it ended."""

    from app.models import TaskCheckpoint, TaskExecution, TaskStatus

    source = ctx.db.get(TaskExecution, execution_id)
    if source is None or source.status is TaskStatus.DONE:
        return []
    last = (
        ctx.db.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == source.task_id,
            TaskCheckpoint.session_id == source.session_id,
            TaskCheckpoint.created_at >= source.created_at,
            TaskCheckpoint.checkpoint_type.in_(
                ("validation_step_completion", "validation_task_completion")
            ),
        )
        .order_by(TaskCheckpoint.id.desc())
        .first()
    )
    verdict = json.loads(last.state_snapshot or "{}") if last else {}
    refused = verdict.get("status") in {"repair_required", "rejected"}
    return [
        "The attempt ended before it was complete, so later steps may be missing. "
        "Compare the Plan with the Task and add what it still needs as new steps.",
        *(str(reason) for reason in (verdict.get("reasons") or [])[:4] if refused),
    ]


def _problems(note: str, change: dict, steps: list[dict[str, Any]]) -> list[str]:
    problems = [f"The reviewer asks for this correction: {note}"]
    if not any(step["verification"] for step in steps):
        problems.append(
            "No step checks the change. Add one at the end with the verification "
            "that fits it, for example the existing tests that cover it."
        )
    behavior = (change.get("review_decision") or {}).get(
        "task_behavior_verification"
    ) or {}
    failing = behavior.get("own_failing_tests") or []
    if failing:
        problems.append(
            f"These tests of the Plan still fail: {', '.join(failing[:10])}. Decide "
            "from the Task whether the code or the test is wrong, and correct that "
            f"one.\n{str(behavior.get('own_failure_report') or '')}".strip()
        )
    if type_errors := errors_to_correct(behavior):
        problems.append(type_errors)
    return problems


def reviewer_request(ctx: OrchestrationRunContext) -> dict[str, str]:
    """What the reviewer asked this attempt for, kept with the change it made.

    Nothing here checks it: that the attempt ended does not say it was done.
    """

    note = str(getattr(ctx.task, "promotion_note", None) or "").strip()
    asked = getattr(ctx, "acceptance_authority_status", None)
    if asked != "verified_request_changes" or not note:
        return {}
    return {"reviewer_request": note}


def sent_back_change(ctx: OrchestrationRunContext) -> tuple[Any, dict] | None:
    """The record of what this attempt was asked to correct, and that change."""

    if getattr(ctx, "acceptance_authority_status", None) != "verified_request_changes":
        return None
    from app.models import RequestChangesIssuanceWitness, TaskExecutionChangeSet

    # The Worker verified this insert-only row under the project lock when it
    # admitted the attempt; the Task's review state has moved on since then.
    witness = ctx.db.get(RequestChangesIssuanceWitness, ctx.task_execution_id)
    if witness is None:
        return None
    return witness, ctx.task_service.changesets.record_payload(
        ctx.db.get(TaskExecutionChangeSet, witness.change_set_id)
    )


def earlier_failures(ctx: OrchestrationRunContext) -> list[dict[str, Any]]:
    """What failed on the changes this one continues, the latest first.

    Each with the attempt and the content it failed on. They say nothing about
    the present content until they are run on it. An attempt started anew
    continues no change and has none.
    """

    from app.models import RequestChangesIssuanceWitness, TaskExecutionChangeSet
    from app.services.orchestration.validation.candidate_checks import (
        candidate_delta_identity,
    )

    if getattr(ctx, "acceptance_authority_status", None) != "verified_request_changes":
        return []
    found: list[dict[str, Any]] = []
    witness = ctx.db.get(RequestChangesIssuanceWitness, ctx.task_execution_id)
    while witness is not None:
        change = ctx.task_service.changesets.record_payload(
            ctx.db.get(TaskExecutionChangeSet, witness.change_set_id)
        )
        review = change.get("review_decision") or {}
        behavior = review.get("task_behavior_verification") or {}
        older = behavior.get("failures_before_task") or {}
        tests = dict.fromkeys(
            (
                *(behavior.get("new_failures") or ()),
                *(behavior.get("own_failing_tests") or ()),
                *(older.get("tests") or ()),
            )
        )
        # A record names only the first failures. Where that left some out, or a
        # run had no complete result, the files are what is run again.
        files = behavior.get("failing_files") or []
        type_errors = (behavior.get("type_check") or {}).get("new_errors") or []
        if tests or files or type_errors:
            validated = review.get("candidate_validation") or {}
            found.append(
                {
                    "task_execution_id": witness.source_task_execution_id,
                    "candidate_identity": validated.get("candidate_identity")
                    or candidate_delta_identity(
                        change, project_dir=Path(str(change.get("artifact_path") or ""))
                    ),
                    "tests": list(tests),
                    **({"files": list(files)} if files else {}),
                    **({"type_errors": type_errors} if type_errors else {}),
                }
            )
        # That attempt may itself have continued an earlier change.
        witness = ctx.db.get(
            RequestChangesIssuanceWitness, witness.source_task_execution_id
        )
    return found


def reviewed_change(ctx: OrchestrationRunContext) -> ReviewedChange | None:
    """The change this attempt was asked to correct, when it can be continued."""

    from app.services.orchestration.validation.path_authority import (
        PathAuthorityError,
    )

    found = sent_back_change(ctx)
    if found is None:
        return None
    witness, change = found
    try:
        steps = _steps(ctx, change, witness.source_session_id)
    except (ValueError, OSError, PathAuthorityError) as exc:
        ctx.logger.warning("[ORCHESTRATION] Reviewed change not continued: %s", exc)
        steps = None
    if steps is None:
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="WARN",
            phase="planning",
            message=(
                "[ORCHESTRATION] The reviewed change cannot be continued on the "
                "present project; planning it anew"
            ),
            details={"reason": "reviewed_change_not_continued"},
        )
        return None
    return ReviewedChange(
        witness.source_task_execution_id,
        steps,
        [
            *_problems(str(ctx.task.promotion_note or "").strip(), change, steps),
            *_unfinished(ctx, witness.source_task_execution_id),
        ],
    )


def show_known_source(
    reviewed: ReviewedChange,
    *,
    ctx: OrchestrationRunContext,
    materialize: Any,
    **_: Any,
) -> None:
    """In place of a search: the project's files that the reviewed change edits."""

    project = Path(ctx.orchestration_state.project_dir)
    paths = [operation["path"] for step in reviewed.steps for operation in step["ops"]]
    ctx.planner_source_materialization = materialize(
        project_dir=project,
        task_description=ctx.prompt,
        planner_contract=ctx.planner_contract,
        supporting_paths=tuple(
            path for path in dict.fromkeys(paths) if (project / path).is_file()
        ),
        source_cache={},
    )


def request_reviewed_correction(
    ctx: OrchestrationRunContext, reviewed: ReviewedChange, *, timeout_seconds: int
) -> dict[str, Any]:
    """Ask for the correction; an answer that cannot be used is asked for once more."""

    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=(
            "[ORCHESTRATION] Continuing the reviewed change of attempt "
            f"{reviewed.task_execution_id}"
        ),
        details={
            "reason": "reviewed_change_continued",
            "source_task_execution_id": reviewed.task_execution_id,
            "steps": len(reviewed.steps),
        },
    )
    ctx.orchestration_state.plan = reviewed.steps
    show_plan_targets(ctx)
    refused = ""
    while True:
        try:
            return request_plan_correction(
                ctx,
                previous_output=json.dumps(reviewed.steps, ensure_ascii=False),
                reasons=reviewed.problems,
                refused_correction=refused,
                timeout_seconds=timeout_seconds,
                reviewed=True,
            )
        except PlanningRepairOutputContractViolation as exc:
            if refused:
                raise
            refused = str(exc)
