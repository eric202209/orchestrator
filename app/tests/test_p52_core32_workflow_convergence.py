"""P52-CORE-32: changes made with a Plan stay usable, without the Plan engine.

The product's API, Worker, review and publication are real. The model's answers
and the Launcher are scripted as in ``test_p52_exec06_iterative_executor``.
"""

# The shared fixtures are arguments of nearly every test here.
# flake8: noqa: F811

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import LogEntry, TaskCheckpoint, TaskExecution, TaskStatus
from app.services.execution import coding_workflow
from app.services.execution.coding_workflow import ITERATIVE, PLAN, attempt_workflow
from app.services.observability import health
from app.services.orchestration.execution.iterative_executor import SYSTEM
from app.services.orchestration.phases import planning_support
from app.tasks import worker
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    DONE,
    choose,
    db_session_factory,
    edit,
    lab,
    world,
)
from app.tests.test_p52_exec17_iterative_capabilities import (
    accept,
    commit,
    create,
    describe,
    latest,
    send_back,
)

OLD_TEXT, NEW_TEXT = "return 1", "return 2"


def _calculator(lab) -> str:
    return (lab.workspace / "calculator.py").read_text()


@pytest.fixture
def planned(lab, monkeypatch):
    """A change made with a Plan, held for review; later runs need no Plan."""

    real = worker.create_agent_runtime
    choose(lab, "plan")
    monkeypatch.setattr(worker, "create_agent_runtime", lambda *a, **k: lab.provider)
    describe(lab, "Make calculator.value return 2 instead of 1.")
    lab.run()
    monkeypatch.setattr(worker, "create_agent_runtime", real)
    lab.candidate = latest(lab)
    assert lab.candidate.change["modified"] == ["calculator.py"], lab.outcome
    with lab.factory() as db:
        assert attempt_workflow(db, db.query(TaskExecution).one()) == PLAN
    # Where the Plan engine is gone, a Task without a choice is iterative.
    choose(lab, None)
    monkeypatch.setattr(coding_workflow, "DEFAULT_WORKFLOW", ITERATIVE)
    monkeypatch.setattr(
        worker, "_execute_planning_phase", lambda **_: pytest.fail("planned again")
    )
    return lab


def test_it_is_accepted_as_it_was_reviewed(planned):
    assert OLD_TEXT in _calculator(planned)
    assert accept(planned, planned.candidate.id).status_code == 200
    assert NEW_TEXT in _calculator(planned)


def test_it_is_rejected_and_publishes_nothing(planned):
    response = planned.client.post(
        f"/api/v1/tasks/{planned.task_id}/change-set/reject",
        json={"task_execution_id": planned.candidate.id},
    )
    assert response.status_code == 200, response.text
    assert OLD_TEXT in _calculator(planned)
    assert accept(planned, planned.candidate.id).status_code == 409


def test_it_is_continued_and_the_correction_needs_its_own_approval(
    planned, monkeypatch
):
    source, second = send_back(
        planned,
        monkeypatch,
        edit("return 1 + 1", NEW_TEXT, "calculator.py"),
        DONE,
        note="Write it as a sum",
    )
    assert second.status is TaskStatus.DONE, planned.outcome
    told = planned.model.requests[0]["messages"][1]["content"]
    assert "Write it as a sum" in told and f"+    {NEW_TEXT}" in told
    with planned.factory() as db:
        assert attempt_workflow(db, db.get(TaskExecution, source.id)) == PLAN
        assert attempt_workflow(db, db.get(TaskExecution, second.id)) == ITERATIVE
    assert accept(planned, source.id).status_code == 409
    assert OLD_TEXT in _calculator(planned)
    assert accept(planned, second.id).status_code == 200
    assert "return 1 + 1" in _calculator(planned)


@pytest.mark.parametrize("spoil", ["project_changed", "no_recorded_originals"])
def test_it_is_not_continued_on_other_files_than_its_own(planned, monkeypatch, spoil):
    if spoil == "project_changed":
        commit(planned, **{"calculator.py": _calculator(planned) + "\n\nUNIT = 1\n"})
    else:
        # Attempts from before accepted Plans recorded what they started from.
        with planned.factory() as db:
            db.query(TaskCheckpoint).filter_by(
                checkpoint_type="validation_plan"
            ).delete()
            db.commit()
    before = _calculator(planned)
    _, second = send_back(planned, monkeypatch, DONE)
    assert second.status is TaskStatus.FAILED
    assert planned.outcome["reason"] == "iterative_continuation_stale"
    assert not planned.model.requests
    assert _calculator(planned) == before


# ------------------------------------------------- planning rules and reports


def _events(lab) -> set[str]:
    with lab.factory() as db:
        rows = [row.log_metadata for row in db.query(LogEntry)]
    return {json.loads(row).get("event_type") for row in rows if row and row[:1] == "{"}


def _completion(lab) -> dict:
    with lab.factory() as db:
        rows = db.query(TaskCheckpoint).filter_by(
            checkpoint_type="validation_task_completion"
        )
        return json.loads(rows.all()[-1].state_snapshot)


def test_a_documentation_change_is_not_judged_by_a_plan_it_does_not_have(lab):
    describe(lab, "Write the documentation: a README.md report with a summary.")
    lab.work(create("README.md", "# Shapes\n\nAreas of shapes.\n"), DONE)
    attempt = latest(lab)
    assert attempt.status is TaskStatus.DONE, lab.outcome
    verdict = _completion(lab)
    assert "bootstrap_task_classification" not in verdict["details"]
    assert "artifact_only_completion" not in verdict["details"]["completion_contract"]
    assert not any("rtifact" in reason for reason in verdict["reasons"])
    assert attempt.review["held_for_review"] is True
    assert not {e for e in _events(lab) if e and e.startswith("planner_")}


def test_an_iterative_failure_does_not_count_as_a_planning_failure(lab):
    lab.work("no tool call")
    with lab.factory() as db:
        attempt = db.query(TaskExecution).one()
        assert attempt.status is TaskStatus.FAILED
        ctx = SimpleNamespace(
            db=db,
            task_id=attempt.task_id,
            session_id=attempt.session_id,
            task_execution_id=attempt.id + 1,
        )
        assert planning_support._count_prior_failed_planning_executions(ctx) == 0


def test_health_names_the_backend_that_works_on_tasks(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_BACKEND", "local_openclaw")
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "openai_chat_completions")
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    assert health._coding_backend()["name"] == "openai_chat_completions"
    details = health.health_payload()[0]["details"]
    assert details["agent_backend"] == details["backend"]["name"]
    assert details["agent_backend"] == "openai_chat_completions"


@pytest.mark.parametrize("enforced", [True, False])
def test_health_says_when_every_task_would_be_refused(monkeypatch, enforced):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "local_openclaw")
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", enforced)
    reported = health._coding_backend()
    unsupported = "workflow_enforcement_unsupported" in " ".join(reported["errors"])
    assert unsupported is enforced
    assert not (enforced and reported["ready"])


def test_related_actions_are_asked_for_and_done_in_one_answer(lab):
    assert "Send related actions together in one answer" in " ".join(SYSTEM.split())
    both = [edit(), create("NOTES.md", "Exact.\n")]
    lab.work(both, DONE)
    change = latest(lab).change
    assert (change["modified"], change["added"]) == (["shapes/area.py"], ["NOTES.md"])
    assert len(lab.model.requests) == 2
