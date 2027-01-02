"""P52-CORE-32: Planning Protocol v2 is retired; its records stay usable."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text

from app.db_migrations import _migration_028_protocol_v2_input_manifest
from app.models import (
    PlanningCheckpoint,
    PlanningMessage,
    PlanningSession,
    Project,
)
from app.services.planning.planning_session_service import PlanningSessionService


GOLDEN = [
    {
        "session_id": 1,
        "session_generation_id": "generation-1",
        "planning_input_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "provider_identity": "local",
        "model_configuration": {
            "planner_model": "model",
            "reasoning_profile": "default",
            "configuration_fingerprint": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        },
        "repository_identity": "repository-1",
        "manifest_hash": "a71ad49f09d2ef4093424047102c93d7451052d989b1a53fca25927f2bb6f554",
        "manifest_id": "manifest:b0e6c5102a7c2a4c50fbeb3604bd9c82",
    },
    {
        "session_id": 7,
        "session_generation_id": "g7",
        "planning_input_hash": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        "provider_identity": "openai",
        "model_configuration": {"backend": "b", "model": "Mé"},
        "repository_identity": "https://user:pw@GitHub.com/A/B.git/",
        "manifest_hash": "7d53c99babef4c208c47d5431c42a7ac9e73bb924e13ba64fee9515a8f2eb5d6",
        "manifest_id": "manifest:409dfbe9627bed6e132498a344182c1d",
    },
    {
        "session_id": 8,
        "session_generation_id": "g8",
        "planning_input_hash": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
        "provider_identity": "p",
        "model_configuration": {"model": "m x"},
        "repository_identity": "",
        "manifest_hash": "a5f85b835ca5f84f8602ceb339adaac41693833023c0fe06739d6952c4e422be",
        "manifest_id": "manifest:c2c5444aa06526f04e1bd162927eaa84",
    },
    {
        "session_id": 9,
        "session_generation_id": "g9",
        "planning_input_hash": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        "provider_identity": "p",
        "model_configuration": {"configuration_fingerprint": ""},
        "repository_identity": "C:\\work\\Dir\\Repo",
        "manifest_hash": "01be27779f3c21c9678bc580277aa272f75f1baa89d40203a24334aa45259bdd",
        "manifest_id": "manifest:187bae59ed0dd70409c72e356bef24a0",
    },
]


def _v2_session(db, *, status: str) -> PlanningSession:
    project = Project(name="Historical planning")
    db.add(project)
    db.flush()
    session = PlanningSession(
        project_id=project.id,
        title="Old session",
        prompt="Plan it",
        status=status,
        protocol_version="v2",
        generation_id="generation-old",
        current_prompt_id="ask-1" if status == "waiting_for_input" else None,
    )
    db.add(session)
    db.flush()
    db.add(
        PlanningMessage(planning_session_id=session.id, role="user", content="Plan it")
    )
    db.add(
        PlanningCheckpoint(
            planning_session_id=session.id,
            stage_name="planning_brief",
            checkpoint_version=1,
            protocol_version="v2",
            session_generation_id="generation-old",
            stage_generation_id="stage-1",
            attempt_id="attempt-1",
            fencing_token="fence-1",
            status="accepted",
            content_hash="a" * 64,
            content='{"kept": true}',
        )
    )
    db.commit()
    return session


def _no_model(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a retired session must not call a model")

    monkeypatch.setattr(
        "app.services.planning.planning_session_service.invoke_runtime_prompt", refuse
    )


def test_a_new_session_cannot_ask_for_protocol_v2(authenticated_client, db_session):
    project = Project(name="New planning")
    db_session.add(project)
    db_session.commit()

    response = authenticated_client.post(
        "/api/v1/planning/sessions",
        json={"project_id": project.id, "prompt": "Plan", "protocol_version": "v2"},
    )

    assert response.status_code == 422
    assert db_session.query(PlanningSession).count() == 0


def test_an_old_session_is_shown_with_its_records(authenticated_client, db_session):
    session = _v2_session(db_session, status="paused")

    response = authenticated_client.get(f"/api/v1/planning/sessions/{session.id}")

    assert response.status_code == 200
    assert response.json()["protocol_version"] == "v2"
    assert response.json()["messages"][0]["content"] == "Plan it"
    assert db_session.query(PlanningCheckpoint).one().content == '{"kept": true}'


@pytest.mark.parametrize("status", ["failed", "waiting_for_input"])
def test_an_old_session_is_not_continued(db_session, monkeypatch, status):
    _no_model(monkeypatch)
    session = _v2_session(db_session, status=status)
    service = PlanningSessionService(db_session)

    with pytest.raises(HTTPException) as refused:
        if status == "failed":
            service.retry(session.id)
        else:
            service.respond(session.id, "an answer")

    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "PLANNING_PROTOCOL_RETIRED"
    db_session.expire_all()
    assert session.status == status
    assert db_session.query(PlanningMessage).count() == 1


def test_an_old_session_never_becomes_a_current_one(db_session, monkeypatch):
    _no_model(monkeypatch)
    session = _v2_session(db_session, status="active")
    service = PlanningSessionService(db_session)
    monkeypatch.setattr(
        service, "schedule_processing", lambda *_a: pytest.fail("not scheduled")
    )

    assert service.recover_active_sessions() == []
    service.process_session(session.id)

    db_session.expire_all()
    assert session.status != "completed"
    assert session.finalized_plan_id is None
    assert session.artifacts == []


def test_an_old_session_can_be_cancelled(db_session):
    session = _v2_session(db_session, status="active")

    PlanningSessionService(db_session).cancel(session.id)

    db_session.expire_all()
    assert session.status == "cancelled"
    assert db_session.query(PlanningCheckpoint).count() == 1


def test_phase28b_rows_are_upgraded_as_before(tmp_path):
    """Values recorded with the code before the retirement."""

    engine = create_engine(f"sqlite:///{tmp_path / 'coarse-input.db'}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE planning_protocol_inputs ("
                "id INTEGER PRIMARY KEY, planning_session_id INTEGER NOT NULL, "
                "protocol_version VARCHAR(16) NOT NULL, "
                "session_generation_id VARCHAR(36) NOT NULL, "
                "input_hash VARCHAR(64) NOT NULL, "
                "engineering_context_identity VARCHAR(512) NOT NULL, "
                "provider_identity VARCHAR(255) NOT NULL, "
                "model_configuration JSON NOT NULL, "
                "repository_identity VARCHAR(512) NOT NULL)"
            )
        )
        for row in GOLDEN:
            connection.execute(
                text(
                    "INSERT INTO planning_protocol_inputs VALUES (:session_id, "
                    ":session_id, 'v2', :session_generation_id, "
                    ":planning_input_hash, 'context', :provider_identity, "
                    ":configuration, :repository_identity)"
                ),
                {
                    **{k: v for k, v in row.items() if k != "model_configuration"},
                    "configuration": json.dumps(row["model_configuration"]),
                },
            )

    _migration_028_protocol_v2_input_manifest(engine)
    _migration_028_protocol_v2_input_manifest(engine)

    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT planning_session_id, input_hash, manifest_hash, manifest_id, "
                "manifest_schema_version, manifest_json FROM planning_protocol_inputs"
            )
        ).all()
    assert len(rows) == len(GOLDEN)
    for (session_id, input_hash, digest, identity, schema, stored), row in zip(
        rows, GOLDEN
    ):
        assert session_id == row["session_id"]
        assert input_hash == digest == row["manifest_hash"]
        assert identity == row["manifest_id"]
        assert schema == "protocol-v2-input-manifest/1.0"
        manifest = json.loads(stored)
        assert manifest["manifest_hash"] == digest
        assert len(manifest["sources"]) == 9
    engine.dispose()
