from __future__ import annotations


from app.config import settings
from app.models import Project, Session as SessionModel
from app.services.orchestration.phases.planning_support import (
    _classify_planning_timeout_failure,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.workspace.artifact_namespace import (
    artifact_namespace_payload,
    event_journal_dir,
    task_report_dir,
)


def test_artifact_namespace_wraps_existing_openclaw_paths_without_renaming(tmp_path):
    payload = artifact_namespace_payload()

    assert payload["canonical_owner"] == "orchestrator"
    assert payload["compatibility_namespace"] == "openclaw"
    assert payload["event_journal_root"] == ".agent/events"
    assert payload["task_report_root"] == ".agent/task-reports"
    assert str(event_journal_dir(tmp_path)).endswith(".agent/events")
    assert str(task_report_dir(tmp_path)).endswith(".agent/task-reports")


def test_start_openclaw_route_remains_backend_neutral_alias(
    authenticated_client, db_session, monkeypatch
):
    project = Project(id=31, name="Compat Project", user_id=1)
    session = SessionModel(id=32, project_id=project.id, name="Compat Session")
    db_session.add_all([project, session])
    db_session.commit()

    async def fake_start_agent_session_payload(db, session_id, *, task_description):
        return {
            "status": "started",
            "session_id": session_id,
            "task_description": task_description,
        }

    monkeypatch.setattr(
        "app.api.v1.endpoints.sessions._start_agent_session_payload",
        fake_start_agent_session_payload,
    )

    response = authenticated_client.post(
        f"/api/v1/sessions/{session.id}/start-openclaw",
        json={"task_description": "Run through backend-neutral alias"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "started"
    assert response.json()["session_id"] == session.id


def test_mobile_api_accepts_legacy_openclaw_header(authenticated_client, monkeypatch):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "mobile-test-key")
    monkeypatch.setattr(settings, "OPENCLAW_API_KEY", "")

    response = authenticated_client.get(
        "/api/v1/mobile/providers/status",
        headers={"X-OpenClaw-API-Key": "mobile-test-key"},
    )

    assert response.status_code == 200
    assert "providers" in response.json()


def test_planning_openclaw_lock_contention_reason_remains_pinned():
    message = (
        "OpenClaw planning failed: session file locked (timeout 10000ms): "
        "pid=123 /root/.openclaw/agents/main/sessions/sessions.json.lock"
    )

    assert PlannerService.is_openclaw_lock_contention(message) is True
    assert _classify_planning_timeout_failure(TimeoutError(message), None) == (
        "planning_openclaw_lock_contention"
    )
