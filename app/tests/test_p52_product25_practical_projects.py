"""P52-PRODUCT-25: everyday work on real projects through both workflows.

Real API, Worker, budget and Completion; the model's answers and the Launcher are
scripted, as in P52-EXEC-06.
"""

import shutil
import subprocess

import pytest

from app.config import settings
from app.models import Project
from app.models import Session as SessionModel
from app.models import Task, TaskStatus
from app.tests import test_p46d04_canonical_lifecycle_reliability as plan_world
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    DONE,
    TESTS,
    call,
    db_session_factory,
    edit,
    GOOD,
    lab,
    world,
)

NO_SOURCE = "No core implementation source files were produced"


def _original(workspace, path, text):
    (workspace / path).parent.mkdir(parents=True, exist_ok=True)
    (workspace / path).write_text(text)
    git = ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
    for arguments in (["add", "-A", "-f"], ["commit", "-qm", path]):
        subprocess.run([*git, *arguments], cwd=workspace, check=True)


def _describe(world, title, text):  # noqa: F811
    with world.factory() as db:
        task = db.get(Task, world.task_id)
        task.title, task.description = title, f"{title}\n\n{text}"
        db.commit()


def _error(world):  # noqa: F811
    with world.factory() as db:
        return db.get(Task, world.task_id).error_message


# ------------------------------------------------- what a finished change can be


@pytest.mark.parametrize(
    "path",
    "tests/test_zero.py INSTALL.md pyproject.toml Dockerfile locale/fr.json".split(),
)
def test_a_change_without_program_source_reaches_the_reviewer(lab, path):  # noqa: F811
    _describe(lab, "Complete the project", "What is missing should be added.")
    content = {
        "tests/test_zero.py": "def test_zero():\n    assert 0 == 0\n",
        "locale/fr.json": "{}\n",
    }.get(path, "name = 'x'\n")
    state = lab.work(call("create_file", path=path, content=content), DONE)

    assert state["task"] is TaskStatus.DONE, _error(lab)
    assert state["review"]["held_for_review"] is True
    assert not (lab.workspace / path).exists()
    assert plan_world._accept(lab).status_code == 200
    assert (lab.workspace / path).read_text() == content


@pytest.mark.parametrize("path", ["main.go", "src/lib.rs", "app/Main.kt", "db/a.sql"])
def test_a_language_without_checks_is_held_as_unverified(lab, path):  # noqa: F811
    _original(lab.workspace, path, "value 1\n")
    _describe(lab, "Raise the value", "The value should be 2.")
    state = lab.work(call("edit_file", path=path, old="1", new="2"), DONE)

    assert state["task"] is TaskStatus.DONE, _error(lab)
    review = state["review"]
    assert review["held_for_review"] and not review["publication_eligible"]
    assert review["verification_insufficient"] is True


@pytest.mark.parametrize("policy", ["hold_all", "auto_publish_all"])
def test_a_plan_can_change_another_language(world, monkeypatch, policy):  # noqa: F811
    monkeypatch.setattr(settings, "WORKSPACE_REVIEW_POLICY", policy)
    _original(world.workspace, "main.go", "func value() int { return 1 }\n")
    _describe(world, "Raise the value", "`value` in main.go should return 2.")
    step = {
        **plan_world._calculator_plan()[0],
        "expected_files": ["main.go"],
        "verification": "test -s main.go",
        "ops": [
            {
                "op": "replace_in_file",
                "path": "main.go",
                "old": "return 1",
                "new": "return 2",
            }
        ],
    }
    world.provider = plan_world._DeterministicProviderAdapter([step])
    plan_world._launcher(monkeypatch)
    world.run()

    state = world.state()
    assert state["task"] is TaskStatus.DONE, _error(world)
    # Nothing checked it, so no policy publishes it without a person.
    assert state["review"]["verification_insufficient"] is True
    assert state["review"]["held_for_review"] is True
    assert "return 1" in (world.workspace / "main.go").read_text()


def test_both_sides_of_a_mixed_project_can_change_together(lab):  # noqa: F811
    _original(lab.workspace, "web/app.js", "export const a = 1;\n")
    state = lab.work(
        edit(), call("edit_file", path="web/app.js", old="1", new="2"), TESTS, DONE
    )
    assert state["task"] is TaskStatus.DONE, _error(lab)
    assert state["review"]["held_for_review"] is True


def test_a_task_can_bring_another_language(lab):  # noqa: F811
    script = call("create_file", path="web/app.js", content="export const a = 1;\n")
    state = lab.work(edit(), script, TESTS, DONE)
    assert state["task"] is TaskStatus.DONE, _error(lab)
    assert state["review"]["held_for_review"] is True
    behavior = state["review"]["task_behavior_verification"]
    assert behavior["files_without_check"] == ["web/app.js"]


# ------------------------------------------------------------- what the model knows


def test_the_iterative_model_gets_the_brief_and_rules_of_the_project(
    lab,  # noqa: F811
):
    with lab.factory() as db:
        project = db.get(Project, lab.project_id)
        project.description = "Shapes for the floor planner."
        project.project_rules = "Keep Python 3.9 working."
        db.commit()
    lab.work(edit(), TESTS, DONE)
    asked = lab.model.requests[0]["messages"][1]["content"]
    assert "About the project:\nShapes for the floor planner." in asked
    assert "Rules of the project:\nKeep Python 3.9 working." in asked


# ------------------------------------------------------ continuing after a review


def _add_second_task(lab):  # noqa: F811
    response = lab.client.post(
        "/api/v1/tasks",
        json={
            "project_id": lab.project_id,
            "title": "Second",
            "description": "Second thing",
            "coding_workflow": "iterative",
        },
    )
    assert response.status_code == 201, response.text


def _session(lab):  # noqa: F811
    with lab.factory() as db:
        session = db.get(SessionModel, lab.session_id)
        return session.status, session.last_alert_message


@pytest.mark.parametrize("case", ["waiting", "stopped", "finished"])
def test_accept_continues_only_a_session_that_waits_for_it(lab, case):  # noqa: F811
    with lab.factory() as db:
        db.get(SessionModel, lab.session_id).execution_mode = "automatic"
        db.commit()
    if case != "finished":
        _add_second_task(lab)
    lab.work(edit(), TESTS, DONE)
    if case == "finished":
        assert _session(lab)[0] == "completed"
        _add_second_task(lab)
    else:
        status, reason = _session(lab)
        assert status == "paused"
        assert "paused for your review of #1 Areas are exact" in reason
        assert "The next Task is Second." in reason
    if case == "stopped":
        assert lab.stop().status_code == 200

    lab.hold_delivery = True
    assert plan_world._accept(lab, "accept").status_code == 200

    started = len(lab.deliveries) == 2
    assert started is (case == "waiting")
    assert (
        _session(lab)[0]
        == {
            "waiting": "running",
            "stopped": "stopped",
            "finished": "completed",
        }[case]
    )


# ------------------------------------------------- from a planned Task list to work


def _commit_plan(lab, **task):  # noqa: F811
    return lab.client.post(
        f"/api/v1/projects/{lab.project_id}/batch-tasks",
        json={"markdown": "# Plan", "tasks": [{"title": "Planned", **task}]},
    )


def test_planned_tasks_can_be_given_the_iterative_workflow(lab):  # noqa: F811
    chosen = _commit_plan(lab, coding_workflow="iterative", plan_position=2)
    assert chosen.status_code == 201, chosen.text
    assert chosen.json()["tasks"][0]["coding_workflow"] == "iterative"
    default = _commit_plan(lab, plan_position=3)
    assert default.json()["tasks"][0]["coding_workflow"] is None


def test_a_planned_choice_that_cannot_run_is_refused_whole(
    lab, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    refused = _commit_plan(lab, coding_workflow="iterative")
    assert refused.status_code == 409
    assert "request limits are not enforced" in refused.json()["detail"]
    with lab.factory() as db:
        assert db.query(Task).count() == 1


# ------------------------------------------------ the next Task starts from here


def _next_task(world, title, text, workflow=None):  # noqa: F811
    """Publish what waits, then run another Task in a session of its own."""

    from app.services.session.session_runtime_service import queue_task_for_session

    assert plan_world._accept(world).status_code == 200
    with world.factory() as db:
        task = Task(
            project_id=world.project_id,
            title=title,
            description=f"{title}\n\n{text}",
            coding_workflow=workflow,
            plan_position=2,
        )
        session = SessionModel(
            project_id=world.project_id,
            name="Next",
            status="pending",
            execution_mode="manual",
            instance_id="next",
        )
        db.add_all([task, session])
        db.commit()
        world.task_id, world.session_id = task.id, session.id
        queue_task_for_session(db, session, task.id)
    return world.state()


def test_the_next_iterative_task_starts_from_the_published_project(
    lab,  # noqa: F811
):
    _original(lab.workspace, "old.txt", "old\n")
    lab.work(edit(), TESTS, DONE)
    # Work of the operator, not committed either.
    (lab.workspace / "old.txt").unlink()
    with (lab.workspace / "calculator.py").open("a") as file:
        file.write("# own remark\n")
    asked = len(lab.model.requests)
    lab.model.answers = [
        *([DONE] * asked),
        call("list_files", path="."),
        call("read_file", path="calculator.py"),
        call("edit_file", path="shapes/area.py", old=GOOD, new="height * width"),
        DONE,
    ]
    state = _next_task(lab, "Swap the factors", "Write the height first.", "iterative")

    assert state["task"] is TaskStatus.DONE, _error(lab)
    assert "old.txt" not in lab.model.seen(asked + 2)
    assert "# own remark" in lab.model.seen(asked + 3)
    assert plan_world._accept(lab).status_code == 200
    assert "return height * width" in (lab.workspace / "shapes/area.py").read_text()


def test_the_next_plan_can_change_the_file_that_was_published(
    world, monkeypatch  # noqa: F811
):
    plan_world._launcher(monkeypatch)
    world.run()
    step = {
        **plan_world._calculator_plan()[0],
        "ops": [
            {
                "op": "append_file",
                "path": "calculator.py",
                "content": "\n\ndef other():\n    return 9\n",
            }
        ],
    }
    world.provider = plan_world._DeterministicProviderAdapter([step])
    state = _next_task(world, "Add other", "Add `other` to calculator.py.")

    assert state["task"] is TaskStatus.DONE, _error(world)
    accepted = plan_world._accept(world)
    assert accepted.status_code == 200, accepted.text
    assert (world.workspace / "calculator.py").read_text() == (
        "def value():\n    return 2\n\n\ndef other():\n    return 9\n"
    )


def test_a_project_can_be_a_folder_of_a_larger_repository(lab):  # noqa: F811
    shutil.rmtree(lab.workspace / ".git")
    subprocess.run(["git", "init", "-q"], cwd=lab.workspace.parent, check=True)
    _original(lab.workspace.parent, "outside.txt", "outside\n")
    state = lab.work(call("list_files", path="."), edit(), TESTS, DONE)

    assert state["task"] is TaskStatus.DONE, _error(lab)
    assert "outside.txt" not in lab.model.seen(2)
    assert plan_world._accept(lab).status_code == 200
    assert GOOD in (lab.workspace / "shapes/area.py").read_text()
