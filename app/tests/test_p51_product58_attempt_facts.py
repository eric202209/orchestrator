"""P51-PRODUCT-58: one derivation of attempt facts for Dashboard, API and Mobile."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.models import (
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.session import session_inspection_service as inspection
from app.services.tasks.attempt_facts import attempt_facts, explain_failure
from app.services.workspace.system_settings import classify_model_lane

STARTED = datetime(2026, 12, 28, 19, 19, 0)
ERROR = "Invalid bounded debug repair output: no_content_change"


def _failed_attempt(db, tmp_path, *, kept: bool, session_status: str = "failed"):
    project = Project(name="facts", workspace_path=str(tmp_path / "facts"))
    db.add(project)
    db.flush()
    session = SessionModel(project_id=project.id, name="s", status=session_status)
    task = Task(
        project_id=project.id,
        title="t",
        status=TaskStatus.FAILED,
        workspace_status="not_created",
        error_message=ERROR,
    )
    db.add_all([session, task])
    db.flush()
    db.add(SessionTask(session_id=session.id, task_id=task.id))
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.FAILED,
        failure_category="execution_failure",
        execution_backend="openai_chat_completions",
        executor_model="model-a",
        tokens_in=100,
        tokens_out=20,
        started_at=STARTED,
        completed_at=STARTED + timedelta(seconds=63.5),
    )
    db.add(execution)
    db.flush()
    db.add(
        TaskExecutionChangeSet(
            project_id=project.id,
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            base_snapshot_key="k",
            snapshot_exists=kept,
            disposition="captured",
            added_files=[],
            modified_files=["a.py"] if kept else [],
            deleted_files=[],
        )
    )
    db.commit()
    return session, task, execution


def test_dashboard_and_mobile_return_the_same_attempt_facts(
    authenticated_client, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "k58")
    _, task, execution = _failed_attempt(db_session, tmp_path, kept=True)

    dashboard = authenticated_client.get(f"/api/v1/tasks/{task.id}")
    mobile = authenticated_client.get(
        f"/api/v1/mobile/tasks/{task.id}", headers={"X-OpenClaw-API-Key": "k58"}
    )

    assert dashboard.status_code == mobile.status_code == 200, mobile.text
    facts = dashboard.json()["latest_attempt"]
    assert facts == mobile.json()["latest_attempt"]
    assert facts["task_execution_id"] == execution.id
    assert facts["duration_seconds"] == 63.5
    assert (facts["tokens_in"], facts["tokens_out"]) == (100, 20)
    assert facts["model"] == "model-a"
    # No request was accounted: unknown is not zero.
    assert facts["model_requests"] is None
    assert "could not be corrected automatically" in facts["failure_explanation"]


def test_a_running_attempt_has_a_duration_and_no_failure(db_session, tmp_path):
    _, _, execution = _failed_attempt(db_session, tmp_path, kept=False)
    execution.status = TaskStatus.RUNNING
    execution.completed_at = None
    execution.started_at = datetime.now(UTC) - timedelta(seconds=30)

    facts = attempt_facts(db_session, execution, ERROR)

    assert 30 <= facts["duration_seconds"] < 60
    assert facts["failure_explanation"] is None


def _record(status, *, stage=None, failing=(), relation=None):
    record = {"verification_status": status, "verification_stage": stage}
    if failing:
        record["repair_progress"] = {"collected": True, "failing": list(failing)}
    if relation:
        record["baseline_comparison"] = {"relation": relation}
    return record


@pytest.mark.parametrize(
    "records, expected",
    [
        ([_record("failed", failing=["t.py::a"], relation="baseline_passed")], True),
        ([_record("failed", failing=["t.py::a"], relation="changed_failures")], False),
        # A later pass of the changed files settles the earlier failure.
        ([_record("failed", failing=["t.py::a"]), _record("passed")], None),
        # Checks of the original project say nothing about the change.
        ([_record("failed", stage="planning_baseline", failing=["t.py::a"])], None),
        ([_record("failed")], None),
        ([], None),
    ],
)
def test_failing_tests_are_the_recorded_ones(
    db_session, tmp_path, monkeypatch, records, expected
):
    from app.services.orchestration.state import persistence

    _, _, execution = _failed_attempt(db_session, tmp_path, kept=True)
    monkeypatch.setattr(
        persistence, "_verification_records", lambda *_a, **_k: records[::-1]
    )

    observed = attempt_facts(db_session, execution, ERROR)["failing_tests"]

    if expected is None:
        assert observed is None
    else:
        assert observed == {"tests": ["t.py::a"], "check_passed_before": expected}


def test_a_stop_by_the_user_is_no_failure(db_session, tmp_path):
    _, _, execution = _failed_attempt(db_session, tmp_path, kept=False)
    assert attempt_facts(db_session, execution, ERROR)["stopped_by_user"] is False
    execution.status = TaskStatus.CANCELLED
    execution.failure_category = "manual_stop"

    facts = attempt_facts(db_session, execution, "Operator requested stop")

    assert facts["stopped_by_user"] is True
    assert facts["failure_explanation"] is None


def test_settings_show_what_each_role_uses_or_why_it_cannot_run(
    authenticated_client, monkeypatch
):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "local_openclaw")

    system = authenticated_client.get("/api/v1/settings").json()["system"]

    roles = {role["label"]: role for role in system["runtime_roles"]}
    assert list(roles) == ["Planning", "Execution", "Correction"]
    assert roles["Execution"]["configured"] is False
    assert roles["Execution"]["problem"]
    assert system["generated_code_execution"]["status"] in {
        "configured",
        "unavailable",
        "disabled",
    }


def test_an_unknown_failure_is_left_to_its_recorded_message():
    assert explain_failure("runtime_error", "boom") is None
    assert "cannot run" in explain_failure(
        "validation_failure", "Verification environment unsupported on step 2: x"
    )


@pytest.mark.parametrize("kept", [True, False])
def test_recovery_says_whether_failed_changes_were_kept(db_session, tmp_path, kept):
    session, task, _ = _failed_attempt(db_session, tmp_path, kept=kept)

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)

    assert recovery["preserved"]["failed_task_changes_kept"] is kept
    assert recovery["preserved"]["failed_task_rolled_back"] is not kept
    assert recovery["tasks"][0]["changes_kept"] is kept
    # A failed attempt is never a reviewable (acceptable) candidate.
    assert recovery["tasks"][0]["reviewable_candidate"] is False
    actions = recovery["recommended_actions"]
    if kept:
        assert actions[0]["action"] == "review_task"
        assert actions[0]["task_id"] == task.id
    else:
        assert "review_task" not in [action["action"] for action in actions]
    assert "could not be corrected automatically" in recovery["stop_reasons"][0]


@pytest.mark.parametrize("status", ["failed", "stopped", "paused"])
def test_the_restart_choice_is_offered_only_where_start_is_allowed(
    db_session, tmp_path, status
):
    session, _, _ = _failed_attempt(
        db_session, tmp_path, kept=False, session_status=status
    )

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)

    offered = "rollback" in [a["action"] for a in recovery["recommended_actions"]]
    allowed = inspection.resolve_session_transition(status, "start").allowed
    assert not offered or allowed


def test_an_openai_compatible_endpoint_is_not_called_hosted():
    lane = classify_model_lane(
        backend="openai_chat_completions", model_family="m", adaptation_profile=""
    )

    assert lane["label"] == "openai_compatible"
    assert lane["capability_tier"] == "unknown"
