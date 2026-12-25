"""Characterize HIGH RISK exception-swallow behavior per the audit.

Each test documents one or more HIGH RISK sites, confirming:
  1. The swallowing handler does not propagate the exception to the caller.
  2. The specific evidence or state affected by the swallowed exception.

No production code is changed here. These are read-only characterizations.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    read_orchestration_state_snapshots,
    record_validation_verdict,
    save_orchestration_checkpoint,
)
from app.services.orchestration.types import ValidationVerdict
from app.services.orchestration.prompt_templates import (
    OrchestrationState,
    OrchestrationStatus,
)


# ─── Shared helpers ───────────────────────────────────────────────────────────


def _journal(project_dir: Path, session_id: int, task_id: int) -> list[dict]:
    path = (
        project_dir / ".agent" / "events" / f"session_{session_id}_task_{task_id}.jsonl"
    )
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _orch_state(
    project_dir: Path, *, session_id: int = 1, task_id: int = 1
) -> OrchestrationState:
    state = OrchestrationState(
        session_id=str(session_id),
        task_description="Characterization task",
        project_name="CharacterizationTest",
        task_id=task_id,
    )
    state._project_dir_override = str(project_dir)
    return state


def _make_ctx(
    project_dir: Path,
    *,
    plan: list | None = None,
    plan_position: int = 1,
) -> Any:
    task = SimpleNamespace(
        title="Char task",
        description="Characterize exception swallow",
        plan_position=plan_position,
        status=None,
        error_message=None,
    )
    orchestration_state = SimpleNamespace(
        plan=plan or [],
        project_dir=project_dir,
        project_context="",
        status=None,
        abort_reason=None,
        reasoning_artifact=None,
    )
    return SimpleNamespace(
        task=task,
        orchestration_state=orchestration_state,
        prompt="Characterization prompt",
        execution_profile="full_lifecycle",
        validation_severity="standard",
        workflow_profile=None,
        workflow_stage=None,
        session_id=1,
        task_id=1,
        task_execution_id=None,
        session_instance_id=None,
        logger=logging.getLogger("test.exception_swallow"),
        emit_live=MagicMock(),
        db=MagicMock(),
        restore_workspace_snapshot_if_needed=None,
    )


def _raising(*_args: Any, **_kw: Any) -> Any:
    raise RuntimeError("injected failure")


# ─── state/persistence.py ─────────────────────────────────────────────────────


def test_health_score_update_failure_does_not_drop_event(tmp_path, monkeypatch):
    """HIGH RISK #21: state/persistence.py:811 (append_orchestration_event).

    _append_health_score_update failure is swallowed. Characterization:
    the main event IS written to the journal before the health update attempt,
    so event-journal evidence is not lost when health updates fail.
    """
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    monkeypatch.setattr(
        "app.services.orchestration.state.persistence._append_health_score_update",
        _raising,
    )

    event = append_orchestration_event(
        project_dir=project_dir,
        session_id=1,
        task_id=1,
        event_type=EventType.PHASE_STARTED,
        details={"phase": "planning"},
    )

    # Caller receives the event payload — no exception propagated.
    assert event["event_type"] == EventType.PHASE_STARTED

    events = _journal(project_dir, 1, 1)
    # Characterization: phase_started event IS present despite health update failure.
    assert any(e["event_type"] == EventType.PHASE_STARTED for e in events)
    # Characterization: health_score_updated absent because the update was suppressed.
    assert not any(e["event_type"] == EventType.HEALTH_SCORE_UPDATED for e in events)


def test_save_checkpoint_event_write_failure_logs_warning_and_leaves_no_journal_entry(
    db_session, tmp_path, monkeypatch, caplog
):
    """HIGH RISK #22: state/persistence.py:932 (save_orchestration_checkpoint).

    append_orchestration_event inside save_orchestration_checkpoint is wrapped in
    a broad try/except. After the fix: failure is logged at WARNING so it is
    visible in logs. CHECKPOINT_SAVED event and state snapshot remain absent from
    replay (the non-fatal behavior is unchanged).
    """
    import logging

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    state = _orch_state(project_dir)

    monkeypatch.setattr(
        "app.services.orchestration.state.persistence.append_orchestration_event",
        _raising,
    )

    with caplog.at_level(
        logging.WARNING, logger="app.services.orchestration.state.persistence"
    ):
        # Does not raise despite the event write failure.
        save_orchestration_checkpoint(
            db_session,
            session_id=1,
            task_id=1,
            prompt="Characterization prompt",
            orchestration_state=state,
            checkpoint_name="autosave_latest",
        )

    # Fix verified: failure is now visible in WARNING logs.
    assert any("CHECKPOINT_SAVED" in r.message for r in caplog.records)

    events = _journal(project_dir, 1, 1)
    # Evidence gap: CHECKPOINT_SAVED event still absent from journal.
    assert not any(e.get("event_type") == EventType.CHECKPOINT_SAVED for e in events)
    snapshots = read_orchestration_state_snapshots(project_dir, 1, 1)
    assert snapshots == []


def test_record_validation_verdict_event_write_failure_logs_warning_and_preserves_memory(
    db_session, tmp_path, monkeypatch, caplog
):
    """HIGH RISK #23: state/persistence.py:982 (record_validation_verdict).

    append_orchestration_event inside record_validation_verdict is wrapped in a
    broad try/except. After the fix: failure is logged at WARNING. The verdict IS
    in orchestration_state.validation_history (in-memory update precedes the
    try/except), while the VALIDATION_RESULT event and state snapshot are absent.
    """
    import logging

    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    state = _orch_state(project_dir)

    monkeypatch.setattr(
        "app.services.orchestration.state.persistence.append_orchestration_event",
        _raising,
    )

    verdict = ValidationVerdict(
        stage="plan",
        status="failed",
        profile="implementation",
        reasons=["Missing test file"],
    )

    with caplog.at_level(
        logging.WARNING, logger="app.services.orchestration.state.persistence"
    ):
        # Does not raise.
        record_validation_verdict(
            db_session,
            session_id=1,
            task_id=1,
            orchestration_state=state,
            verdict=verdict,
        )

    # Fix verified: failure is now visible in WARNING logs.
    assert any("VALIDATION_RESULT" in r.message for r in caplog.records)

    # Verdict IS in in-memory state.
    assert len(state.validation_history) == 1
    assert state.validation_history[0]["status"] == "failed"
    assert state.last_plan_validation["status"] == "failed"

    # Evidence gap: VALIDATION_RESULT event still absent from journal.
    events = _journal(project_dir, 1, 1)
    assert not any(e.get("event_type") == EventType.VALIDATION_RESULT for e in events)
    snapshots = read_orchestration_state_snapshots(project_dir, 1, 1)
    assert snapshots == []


# ─── planning_repair_arbitration_control.py ───────────────────────────────────
