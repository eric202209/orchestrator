from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.routing import APIWebSocketRoute
from fastapi.testclient import TestClient

from app.api.v1.router import api_router
from app.models import LogEntry, Project, Session as SessionModel, Task, User
from app.services.orchestration.lifecycle.authority import derive_lifecycle_authority
from app.services.session.auth_service import create_websocket_ticket
from app.services.session.session_stream_service import (
    _encode_lifecycle_state,
    _prepare_initial_orchestration_events,
    _prepare_initial_log_batch,
    _poll_new_orchestration_events,
)


def test_prepare_initial_log_batch_orders_oldest_to_newest_and_tracks_max_id():
    recent_logs = [
        {"id": 12, "message": "latest"},
        {"id": 9, "message": "middle"},
        {"id": 4, "message": "oldest"},
    ]

    ordered, last_log_id = _prepare_initial_log_batch(recent_logs)

    assert [entry["id"] for entry in ordered] == [4, 9, 12]
    assert last_log_id == 12


def test_poll_new_orchestration_events_returns_empty_when_no_journal(tmp_path):
    events, cursors = _poll_new_orchestration_events(str(tmp_path), 1, {})
    assert events == []
    assert cursors == {}


def test_poll_new_orchestration_events_reads_new_events(tmp_path):
    events_dir = tmp_path / ".agent" / "events"
    events_dir.mkdir(parents=True)
    log_path = events_dir / "session_1_task_5.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "event_type": "phase_started",
                "session_id": 1,
                "task_id": 5,
                "details": {},
            }
        )
        + "\n"
        + json.dumps(
            {
                "event_type": "step_finished",
                "session_id": 1,
                "task_id": 5,
                "details": {},
            }
        )
        + "\n"
    )

    events, cursors = _poll_new_orchestration_events(str(tmp_path), 1, {})
    assert len(events) == 2
    assert events[0]["event_type"] == "phase_started"
    assert cursors[5] == 2


def test_poll_new_orchestration_events_respects_cursor(tmp_path):
    events_dir = tmp_path / ".agent" / "events"
    events_dir.mkdir(parents=True)
    log_path = events_dir / "session_2_task_3.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "event_type": "phase_started",
                "session_id": 2,
                "task_id": 3,
                "details": {},
            }
        )
        + "\n"
        + json.dumps(
            {
                "event_type": "step_finished",
                "session_id": 2,
                "task_id": 3,
                "details": {},
            }
        )
        + "\n"
        + json.dumps(
            {
                "event_type": "task_completed",
                "session_id": 2,
                "task_id": 3,
                "details": {},
            }
        )
        + "\n"
    )

    # First poll reads all 3
    events, cursors = _poll_new_orchestration_events(str(tmp_path), 2, {})
    assert len(events) == 3
    assert cursors[3] == 3

    # Second poll with cursor at 3 should return nothing new
    events2, cursors2 = _poll_new_orchestration_events(str(tmp_path), 2, cursors)
    assert events2 == []
    assert cursors2[3] == 3


def test_prepare_initial_orchestration_events_replays_recent_backlog_only(tmp_path):
    events_dir = tmp_path / ".agent" / "events"
    events_dir.mkdir(parents=True)
    log_path = events_dir / "session_3_task_9.jsonl"
    log_path.write_text(
        "".join(
            json.dumps(
                {
                    "event_type": "step_finished",
                    "session_id": 3,
                    "task_id": 9,
                    "details": {"index": index},
                }
            )
            + "\n"
            for index in range(5)
        )
    )

    events, cursors = _prepare_initial_orchestration_events(
        str(tmp_path), 3, replay_limit=2
    )

    assert [event["details"]["index"] for event in events] == [3, 4]
    assert cursors[9] == 5


def _iter_flat_routes(router: object):
    """Yield leaf routes from a router, handling FastAPI 0.137+ _IncludedRouter wrappers."""
    for route in getattr(router, "routes", []):
        if hasattr(route, "effective_candidates"):
            # FastAPI 0.137.0+: _IncludedRouter stores sub-routes lazily.
            for ctx in route.effective_candidates():
                sr = getattr(ctx, "starlette_route", None)
                if sr is not None:
                    yield sr
                elif hasattr(ctx, "effective_candidates"):
                    yield from _iter_flat_routes(ctx)
        else:
            yield route


def test_session_logs_websocket_route_has_no_http_auth_dependency():
    websocket_route = next(
        route
        for route in _iter_flat_routes(api_router)
        if isinstance(route, APIWebSocketRoute)
        and route.path == "/sessions/{session_id}/logs/stream"
    )

    dependency_calls = {
        dependant.call
        for dependant in websocket_route.dependant.dependencies
        if dependant.call is not None
    }

    dependency_names = {
        getattr(call, "__name__", repr(call)) for call in dependency_calls
    }

    assert "get_current_active_user" not in dependency_names


UPDATED_AT = datetime(2026, 9, 16, 17, 27, 57, 123456)
RETRY_ETA = datetime(2026, 9, 16, 17, 30)


@pytest.fixture
def stream_session(db_session, db_session_factory, monkeypatch):
    """Return a factory for a Session and the URL query that may stream it."""

    monkeypatch.setattr(
        "app.services.session.session_stream_service.create_db_session",
        db_session_factory,
    )

    def make(**fields):
        user = User(email="stream@example.com", hashed_password="x", is_active=True)
        db_session.add(user)
        db_session.flush()
        project = Project(name="Stream", user_id=user.id)
        db_session.add(project)
        db_session.flush()
        task = Task(project_id=project.id, title="Stream task")
        db_session.add(task)
        db_session.flush()
        if fields.get("continuation_kind"):
            fields["continuation_task_id"] = task.id
        session = SessionModel(
            project_id=project.id,
            name="Stream",
            instance_id="stream-1",
            lifecycle_updated_at=UPDATED_AT,
            **fields,
        )
        db_session.add(session)
        db_session.flush()
        db_session.add(
            LogEntry(
                session_id=session.id,
                session_instance_id="stream-1",
                level="INFO",
                message="recorded line",
            )
        )
        db_session.commit()
        return session.id, f"ticket={create_websocket_ticket(user.id).ticket}"

    return make


@pytest.fixture
def stream_client(api_app):
    """Close the socket when the stream ends, as the ASGI server does.

    Without this, a stream that stops early makes ``receive_json`` wait forever.
    """

    async def app(scope, receive, send):
        await api_app(scope, receive, send)
        await send({"type": "websocket.close", "code": 1000})

    return TestClient(app)


def _receive_until(websocket, last_type):
    messages = []
    while not messages or messages[-1]["type"] != last_type:
        messages.append(websocket.receive_json())
    return messages


def test_session_logs_stream_delivers_lifecycle_state_to_the_end(
    stream_client, stream_session
):
    session_id, query = stream_session(status="failed")

    with stream_client.websocket_connect(
        f"/api/v1/sessions/{session_id}/logs/stream?{query}"
    ) as websocket:
        messages = _receive_until(websocket, "session_ended")

    assert [m["type"] for m in messages] == ["connected", "log", "session_ended"]
    assert messages[1]["message"] == "recorded line"
    for message in (messages[0], messages[2]):
        state = message["orchestration_state"]
        assert state["last_transition_at"] == UPDATED_AT.isoformat()
        assert state["logical_terminal"] is True


def test_session_status_stream_delivers_lifecycle_state_to_the_end(
    stream_client, stream_session
):
    session_id, query = stream_session(status="failed")

    with stream_client.websocket_connect(
        f"/api/v1/sessions/{session_id}/status?{query}"
    ) as websocket:
        messages = _receive_until(websocket, "session_terminal")

    assert [m["type"] for m in messages] == [
        "connected",
        "status_update",
        "session_terminal",
    ]
    for state in (
        messages[0]["orchestration_state"],
        messages[1]["status"]["orchestration_state"],
        messages[2]["orchestration_state"],
    ):
        assert state["last_transition_at"] == UPDATED_AT.isoformat()


def test_session_status_stream_delivers_a_pending_retry_time(
    stream_client, stream_session
):
    session_id, query = stream_session(
        status="retry_pending",
        is_active=True,
        continuation_kind="celery_retry",
        continuation_retry_count=1,
        continuation_retry_eta=RETRY_ETA,
    )

    with stream_client.websocket_connect(
        f"/api/v1/sessions/{session_id}/status?{query}"
    ) as websocket:
        messages = _receive_until(websocket, "status_update")

    state = messages[-1]["status"]["orchestration_state"]
    assert state["retry_eta"] == RETRY_ETA.isoformat()
    assert state["logical_terminal"] is False


def test_lifecycle_encoding_keeps_the_offset_and_the_internal_type(db_session):
    changed_at = UPDATED_AT.replace(tzinfo=timezone(timedelta(hours=-4)))
    authority = replace(
        derive_lifecycle_authority(db_session, SessionModel(status="failed")),
        last_transition_at=changed_at,
    )

    encoded = _encode_lifecycle_state(authority)

    assert encoded["last_transition_at"] == "2026-09-16T17:27:57.123456-04:00"
    assert authority.as_projection()["last_transition_at"] is changed_at
    assert encoded.keys() == authority.as_projection().keys()
