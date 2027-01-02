"""P52-CORE-32-R1: the Human Guidance rule store is gone, its records are not."""

from sqlalchemy import inspect

from app.config import Settings
from app.main import app
from app.models import (
    GuidanceScope,
    HumanGuidance,
    HumanGuidanceRevision,
    Project,
    Task,
    TaskStatus,
)
from app.services.tasks.task_deletion import delete_task_owned_graph


def test_only_operator_remarks_keep_a_guidance_route():
    paths = {route.path for route in app.routes if "guidance" in route.path}
    assert paths == {"/api/v1/sessions/{session_id}/operator-guidance"}


def test_an_old_environment_with_the_removed_switches_still_loads(monkeypatch):
    monkeypatch.setenv("HUMAN_GUIDANCE_TABLE_ENABLED", "True")
    monkeypatch.setenv("HUMAN_GUIDANCE_CONFLICT_DETECTION_ENABLED", "True")
    assert not hasattr(Settings(), "HUMAN_GUIDANCE_TABLE_ENABLED")


def test_stored_rules_stay_and_are_deleted_with_their_task(db_session):
    assert {
        "human_guidance",
        "human_guidance_revisions",
        "human_guidance_usage",
        "human_guidance_conflicts",
        "human_guidance_activations",
    } <= set(inspect(db_session.get_bind()).get_table_names())
    project = Project(name="old-rules")
    db_session.add(project)
    db_session.flush()
    task = Task(project_id=project.id, title="old", status=TaskStatus.DONE)
    db_session.add(task)
    db_session.flush()
    rule = HumanGuidance(
        project_id=project.id, task_id=task.id, scope=GuidanceScope.TASK, message="old"
    )
    db_session.add(rule)
    db_session.flush()
    db_session.add(
        HumanGuidanceRevision(guidance_id=rule.id, revision=1, message="old")
    )
    db_session.commit()

    delete_task_owned_graph(db_session, [task.id])
    db_session.commit()
    assert db_session.query(HumanGuidance).count() == 0
    assert db_session.query(HumanGuidanceRevision).count() == 0
