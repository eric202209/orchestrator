"""The live log stream of the ClawMobile app, through the real key check."""

import time

import pytest
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.models import LogEntry, Project, Session as SessionModel

KEY = {"X-OpenClaw-API-Key": "stream-key"}


@pytest.fixture
def session_id(db_session, monkeypatch):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "stream-key")
    project = Project(name="Stream", workspace_path="/tmp/stream")
    db_session.add(project)
    db_session.flush()
    session = SessionModel(
        project_id=project.id, name="Run", status="running", is_active=True
    )
    db_session.add(session)
    db_session.flush()
    db_session.add(LogEntry(session_id=session.id, level="INFO", message="first"))
    db_session.commit()
    return session.id


def _url(session_id, query=""):
    return f"/api/v1/mobile/sessions/{session_id}/logs/stream{query}"


@pytest.mark.parametrize("headers", [KEY, {"Authorization": "Bearer stream-key"}])
def test_a_phone_with_the_key_receives_the_log(api_client, session_id, headers):
    with api_client.websocket_connect(_url(session_id), headers=headers) as stream:
        assert stream.receive_json()["message"] == "first"


def test_the_stream_ends_when_the_phone_leaves(api_client, session_id, monkeypatch):
    ended = []
    monkeypatch.setattr(
        "app.api.v1.endpoints.mobile.unregister_stream_connection", ended.append
    )
    started = time.monotonic()
    with api_client.websocket_connect(_url(session_id), headers=KEY) as stream:
        stream.receive_json()
    assert ended == ["mobile_session_logs"]
    assert time.monotonic() - started < 5


def test_the_stream_needs_the_key_in_a_header(api_client, session_id):
    for headers, query in (
        ({}, ""),
        ({"X-OpenClaw-API-Key": "x"}, ""),
        ({}, "?api_key=stream-key"),
    ):
        with pytest.raises(WebSocketDisconnect) as refused:
            with api_client.websocket_connect(
                _url(session_id, query), headers=headers
            ) as stream:
                stream.receive_json()
        assert refused.value.code == 1008


def test_the_stream_is_refused_when_no_key_is_configured(
    api_client, session_id, monkeypatch
):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "")
    monkeypatch.setattr(settings, "OPENCLAW_API_KEY", "")
    with pytest.raises(WebSocketDisconnect) as refused:
        with api_client.websocket_connect(_url(session_id), headers=KEY):
            pass
    assert refused.value.code == 1011
