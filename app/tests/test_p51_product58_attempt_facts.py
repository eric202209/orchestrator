"""P51-PRODUCT-58: one derivation of attempt facts for Dashboard, API and Mobile."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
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
from app.services.auth.rate_limit import clear_auth_rate_limits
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


def _interrupt(db, session, task, execution):
    """What crash recovery leaves behind."""

    execution.status = TaskStatus.CANCELLED
    execution.failure_category = None
    task.status = TaskStatus.PENDING
    task.error_message = "Recovered stale running session"
    session.status = "stopped"
    db.commit()


@pytest.mark.parametrize("kept", [True, False])
def test_an_interrupted_attempt_is_not_shown_as_never_started(
    db_session, tmp_path, kept
):
    session, task, execution = _failed_attempt(db_session, tmp_path, kept=kept)
    _interrupt(db_session, session, task, execution)

    facts = attempt_facts(db_session, execution, task.error_message)
    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)

    assert "interrupted" in facts["failure_explanation"]
    assert facts["stopped_by_user"] is False
    assert recovery["stop_reasons"][0] == facts["failure_explanation"]
    entry = recovery["tasks"][0]
    # The status keeps its published values; the new field tells the difference.
    assert (entry["status"], entry["ended_early"]) == ("not_started", True)
    assert entry["changes_kept"] is kept
    assert entry["reviewable_candidate"] is False
    assert recovery["preserved"]["failed_task_changes_kept"] is kept
    assert recovery["preserved"]["remaining_plan_intact"] is False
    offered = [action["action"] for action in recovery["recommended_actions"]]
    assert ("review_task" in offered) is kept


def test_a_stop_or_pause_by_the_user_is_no_interruption(db_session, tmp_path):
    session, task, execution = _failed_attempt(db_session, tmp_path, kept=True)
    # Stop keeps a category that was already recorded, and cancels the Task.
    execution.status = TaskStatus.CANCELLED
    task.status = TaskStatus.CANCELLED
    session.status = "stopped"
    db_session.commit()
    assert attempt_facts(db_session, execution, ERROR)["failure_explanation"] is None

    execution.failure_category = "manual_stop"
    task.status = TaskStatus.PENDING
    session.status = "paused"
    db_session.commit()
    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)
    assert recovery["tasks"][0]["failure_explanation"] is None
    # A paused run continues with Resume, not from a review.
    actions = [action["action"] for action in recovery["recommended_actions"]]
    assert "review_task" not in actions


def test_a_pause_does_not_hide_other_interrupted_work(db_session, tmp_path):
    session, task, execution = _failed_attempt(db_session, tmp_path, kept=True)
    _interrupt(db_session, session, task, execution)
    other = Task(project_id=task.project_id, title="other", status=TaskStatus.PENDING)
    db_session.add(other)
    db_session.flush()
    db_session.add(SessionTask(session_id=session.id, task_id=other.id))
    db_session.add(
        TaskExecution(
            session_id=session.id,
            task_id=other.id,
            attempt_number=1,
            status=TaskStatus.CANCELLED,
            failure_category="manual_stop",
        )
    )
    session.status = "paused"
    db_session.commit()

    recovery = inspection.get_session_recovery_context_payload(db_session, session.id)

    explained = {
        t["task_id"]: t["failure_explanation"] is not None for t in recovery["tasks"]
    }
    assert explained == {task.id: True, other.id: False}
    assert recovery["recommended_actions"][0]["task_id"] == task.id


def test_the_model_server_check_is_limited(authenticated_client, monkeypatch):
    from app.api.v1.endpoints import settings as endpoint

    monkeypatch.setattr(endpoint, "check_model_servers", lambda _db: [])
    monkeypatch.setattr(settings, "API_RATE_LIMIT_MAX_ATTEMPTS", 2)
    clear_auth_rate_limits()
    url = "/api/v1/settings/check-model-servers"
    codes = [authenticated_client.get(url).status_code for _ in range(3)]
    clear_auth_rate_limits()
    assert codes == [200, 200, 429]


class _ModelServer:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


@pytest.mark.parametrize(
    "answer, expected",
    [
        (_ModelServer(200, {"data": [{"id": "model-a"}]}), "model_offered"),
        (_ModelServer(200, {"data": [{"id": "other"}]}), "model_missing"),
        (_ModelServer(200), "models_unknown"),
        (_ModelServer(404), "models_unknown"),
        (_ModelServer(401), "key_refused"),
        (_ModelServer(502), "unreachable"),
        (httpx.ConnectError("no"), "unreachable"),
    ],
)
def test_the_model_server_check_says_what_was_observed(
    authenticated_client, monkeypatch, answer, expected
):
    from app.services.planning.providers import direct_openai_compatible as direct

    asked = []

    class Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get(self, url, headers):
            asked.append(url)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(direct.httpx, "Client", Client)
    for name, value in {
        "PLANNING_BACKEND": "openai_chat_completions",
        "PLANNING_DIRECT_BASE_URL": "http://models.test/v1",
        "PLANNER_MODEL": "model-a",
        "EXECUTION_BACKEND": "local_openclaw",
        "DEBUG_REPAIR_BACKEND": "openai_chat_completions",
        "DEBUG_REPAIR_BASE_URL": "http://models.test/v1",
        "DEBUG_REPAIR_MODEL": "model-a",
    }.items():
        monkeypatch.setattr(settings, name, value)

    response = authenticated_client.get("/api/v1/settings/check-model-servers")

    assert response.status_code == 200
    roles = {role["label"]: role["status"] for role in response.json()["roles"]}
    assert roles["Planning"] == expected
    assert roles["Execution"] in {"not_checked", "not_configured"}
    # Only the list of models was requested, once for each server.
    assert asked == ["http://models.test/v1/models"]
