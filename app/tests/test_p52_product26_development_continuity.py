"""P52-PRODUCT-26: later Tasks, languages and the record of what each Task changed.

Real API, Worker and publication; model answers and the Launcher are scripted.
"""

import pytest

from app.config import settings
from app.models import Session as SessionModel
from app.models import Task, TaskStatus
from app.services.session.session_runtime_service import queue_task_for_session
from app.services.workspace.checkpoint_service import CheckpointService
from app.tests import test_p46d04_canonical_lifecycle_reliability as plan_world
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    DONE,
    TESTS,
    call,
    db_session_factory,
    edit,
    lab,
    world,
)
from app.tests.test_p52_product25_practical_projects import (
    _describe,
    _error,
    _next_task,
    _original,
)

NEW = call("create_file", path="shapes/new.py", content="N = 1\n")


def _step(operations):
    return {
        **plan_world._calculator_plan()[0],
        "expected_files": sorted({item["path"] for item in operations}),
        "ops": operations,
    }


def _content(world):  # noqa: F811
    answer = world.client.get(
        f"/api/v1/tasks/{world.task_id}/change-set/diff",
        params={"task_execution_id": world.state()["execution_id"]},
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


# ------------------------------------------------------- languages and publication


@pytest.mark.parametrize("script", [None, "changed", "new"])
def test_only_checked_languages_are_published_without_a_person(
    world, monkeypatch, script  # noqa: F811
):
    monkeypatch.setattr(settings, "WORKSPACE_REVIEW_POLICY", "auto_publish_all")
    monkeypatch.setattr(
        "app.services.orchestration.phases.completion_flow._run_evaluator",
        lambda **_: {"verdict": "PASS", "candidate_evidence_status": "complete"},
    )
    plan_world._launcher(monkeypatch)
    operations = list(plan_world._calculator_plan()[0]["ops"])
    page = world.workspace / "web/app.js"
    if script == "new":
        operations.append(
            {"op": "write_file", "path": "web/app.js", "content": "let a = 2;\n"}
        )
    if script == "changed":
        _original(world.workspace, "web/app.js", "let a = 1;\n")
        operations.append(
            {"op": "replace_in_file", "path": "web/app.js", "old": "1", "new": "2"}
        )
    _describe(
        world,
        "Correct the value",
        "`value` in calculator.py should return 2, also on the page.\n\n"
        "Independent acceptance contract (required):\n"
        "- `python -m pytest -q test_calculator.py`\n",
    )
    world.provider = plan_world._DeterministicProviderAdapter([_step(operations)])
    world.run()

    state = world.state()
    assert state["task"] is TaskStatus.DONE, _error(world)
    behavior = state["review"]["task_behavior_verification"]
    assert behavior["status"] == "explicit_acceptance_passed"
    source = world.workspace / "calculator.py"
    if not script:
        assert "return 2" in source.read_text()
        return
    # The passing Python test says nothing about the page.
    assert behavior["files_without_check"] == ["web/app.js"]
    assert state["review"]["held_for_review"] is True
    assert "return 1" in source.read_text()
    assert plan_world._accept(world).status_code == 200
    assert page.read_text() == "let a = 2;\n"


# --------------------------------------------- what an accepted Task had changed


def test_accepted_changes_stay_attributed_to_their_task(lab):  # noqa: F811
    path = lab.workspace / "shapes/area.py"
    path.write_text(path.read_text() + "# own remark\n")  # not committed
    before = path.read_text()
    lab.work(edit(), NEW, TESTS, DONE)
    first, asked = (lab.task_id, lab.session_id), len(lab.model.requests)
    lab.model.answers = [
        *([DONE] * asked),
        call("read_file", path="shapes/area.py"),
        call("edit_file", path="shapes/area.py", old="# own remark", new="# remark"),
        DONE,
    ]
    _next_task(lab, "Shorten the remark", "Shorten the remark.", "iterative")
    assert plan_world._accept(lab).status_code == 200
    second = _content(lab)
    lab.task_id, lab.session_id = first
    content = _content(lab)

    # Two accepted Tasks in one file, and nothing committed in between.
    assert content["status"] == second["status"] == "complete"
    files = {item["path"]: item for item in content["files"]}
    assert all(item["limitation"] is None for item in files.values())
    assert "own remark" not in "".join(
        line
        for line in files["shapes/area.py"]["diff"].splitlines()
        if line[:1] in "+-"
    )
    assert "-# own remark" in second["files"][0]["diff"]
    kept = list(lab.workspace.parent.parent.rglob("originals/shapes/area.py"))
    assert before in [item.read_text() for item in kept]


def test_an_older_record_says_what_is_missing(lab):  # noqa: F811
    lab.work(edit(), TESTS, DONE)
    assert plan_world._accept(lab).status_code == 200
    for item in lab.workspace.parent.parent.rglob("originals/shapes/area.py"):
        item.unlink()
    (file,) = _content(lab)["files"]
    assert file["diff"] is None
    assert file["limitation"] == "The content before this accepted change was not kept."


# ------------------------------------------- every attempt has the project's files


@pytest.mark.parametrize("case", ["resumed", "without_position"])
def test_published_new_files_reach_every_later_attempt(
    lab, monkeypatch, case  # noqa: F811
):
    from app.tasks import worker

    lab.work(edit(), NEW, TESTS, DONE)
    assert plan_world._accept(lab).status_code == 200
    asked = len(lab.model.requests)
    lab.model.answers = [
        *([DONE] * asked),
        call("read_file", path="shapes/new.py"),
        call("edit_file", path="shapes/new.py", old="N = 1", new="N = 2"),
        DONE,
    ]
    with lab.factory() as db:
        task = Task(
            project_id=lab.project_id,
            title="Raise N",
            description="Raise N\n\nSet N in shapes/new.py to 2.",
            coding_workflow="iterative",
            plan_position=2 if case == "resumed" else None,
        )
        session = SessionModel(
            project_id=lab.project_id,
            name="Next",
            status="pending",
            execution_mode="manual",
            instance_id="next",
        )
        db.add_all([task, session])
        db.commit()
        lab.task_id, lab.session_id = task.id, session.id
        if case == "resumed":
            CheckpointService(db).save_checkpoint(
                session_id=session.id,
                checkpoint_name="autosave_latest",
                context_data={"task_id": task.id},
                orchestration_state={"plan": []},
                current_step_index=0,
                step_results=[],
            )
            publish = worker.execute_orchestration_task.apply_async
            monkeypatch.setattr(
                worker.execute_orchestration_task,
                "apply_async",
                lambda *, kwargs, **options: publish(
                    kwargs={**kwargs, "resume_checkpoint_name": "autosave_latest"},
                    **options,
                ),
            )
        queue_task_for_session(db, session, task.id)

    assert lab.state()["task"] is TaskStatus.DONE, _error(lab)
    assert "N = 1" in lab.model.seen(asked + 2)
