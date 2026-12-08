"""P46D-05 entry check: contained mode accepts ordinary single-step Plans.

The contained route has no inspection channel, so the product must not add an
inspection step to a Plan, or require one from the model. These cases run the
production Worker, Planning, Validator and Sandbox Gateway; only the provider
and the Launcher client are scripted.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from app.config import settings
from app.models import LogEntry, Task, TaskStatus
from app.services.orchestration.phases.planning_plan_shape import (
    single_step_plan_is_complete_for_contained_route,
    split_repaired_single_step_full_lifecycle_plan,
)
from app.tests.test_p41_product_01_deterministic_e2e import _calculator_plan
from app.tests.test_p46d04_canonical_lifecycle_reliability import (  # noqa: F401
    _launcher,
    db_session_factory,
    world,
)

README = "# Calc\n\nvalue() returns 5 by default.\n"
DOCUMENTATION_TASK = (
    "README.md says that value() returns 5, but calculator.py shows a different "
    "value. Correct README.md so it matches calculator.py. Documentation only: do "
    "not change any Python file. No tests are required."
)


@pytest.fixture(autouse=True)
def _declared_repair_context(monkeypatch):
    """Without a declared context, the 8,000-character fallback skips the repair."""

    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)


def _documentation_plan(verification=None):
    return [
        {
            "step_number": 1,
            "description": "Correct the documented return value.",
            "commands": [],
            "verification": verification,
            "rollback": None,
            "expected_files": ["README.md"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "README.md",
                    "old": "returns 5",
                    "new": "returns 1",
                }
            ],
        }
    ]


def _run(world, plan, *, documentation=False, repair=None):  # noqa: F811
    """Run one attempt; ``repair`` is the Planning Repair answer."""

    (world.workspace / "README.md").write_text(README)
    subprocess.run(["git", "add", "."], cwd=world.workspace, check=True)
    subprocess.run(
        ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
        + ["commit", "-qm", "readme"],
        cwd=world.workspace,
        check=True,
    )
    if documentation:
        with world.factory() as db:
            task = db.get(Task, world.task_id)
            task.title = "Correct README.md"
            task.description = DOCUMENTATION_TASK
            db.commit()
    repairs: list[str] = []

    async def invoke_prompt(prompt, **_kwargs):
        repairs.append(prompt)
        return {"status": "completed", "output": json.dumps(repair or plan)}

    world.provider.plan = plan
    world.provider.invoke_prompt = invoke_prompt
    world.run()
    with world.factory() as db:
        steps = db.get(Task, world.task_id).steps
        messages = [row.message for row in db.query(LogEntry).all()]
    return (json.loads(steps) if isinstance(steps, str) else steps), repairs, messages


def _assert_held_for_review(world):  # noqa: F811
    state = world.state()
    assert (state["task"], state["execution"]) == (TaskStatus.DONE, TaskStatus.DONE)
    assert state["change_set"] == "done"
    assert state["review"]["held_for_review"] is True


def test_single_step_coding_plan_runs_without_synthetic_inspection(
    world, monkeypatch  # noqa: F811
):
    launcher = _launcher(monkeypatch)
    steps, repairs, _ = _run(world, _calculator_plan())

    _assert_held_for_review(world)
    assert repairs == []
    assert launcher.requests
    assert [step["step_number"] for step in steps] == [1, 2]
    assert steps[0]["ops"] == _calculator_plan()[0]["ops"]
    assert steps[1]["verification"] == _calculator_plan()[0]["verification"]
    assert "rg --files" not in json.dumps(steps)


def test_single_step_documentation_plan_needs_no_extra_steps(
    world, monkeypatch  # noqa: F811
):
    _launcher(monkeypatch)
    steps, repairs, _ = _run(world, _documentation_plan(), documentation=True)

    _assert_held_for_review(world)
    assert repairs == []
    assert len(steps) == 1
    assert steps[0]["ops"] == _documentation_plan()[0]["ops"]


def test_failed_verification_still_fails_the_single_step_attempt(
    world, monkeypatch  # noqa: F811
):
    launcher = _launcher(monkeypatch)
    launcher.fail_from = 1
    _run(world, _calculator_plan())

    assert launcher.requests
    assert world.state()["task"] == TaskStatus.FAILED
    assert not world.state()["review"].get("held_for_review")


def test_coding_plan_without_required_verification_is_still_refused(
    world, monkeypatch  # noqa: F811
):
    """The Task asks for a passing test, so a bare edit is not enough."""

    launcher = _launcher(monkeypatch)
    steps, repairs, _ = _run(world, [{**_calculator_plan()[0], "verification": None}])

    assert repairs
    assert steps is None
    assert launcher.requests == []
    assert world.state()["task"] == TaskStatus.FAILED


def test_model_requested_inspection_is_still_refused(world, monkeypatch):  # noqa: F811
    launcher = _launcher(monkeypatch)
    inspect = {
        "step_number": 1,
        "description": "Inspect the workspace.",
        "commands": ["rg --files . | sort"],
        "verification": None,
        "rollback": None,
        "expected_files": [],
    }
    edit = {**_calculator_plan()[0], "step_number": 2}
    _run(world, [inspect, edit])

    assert launcher.requests == []
    assert world.state()["task"] == TaskStatus.FAILED


def test_repair_that_shrinks_a_multi_step_plan_is_still_stopped(
    world, monkeypatch  # noqa: F811
):
    """An operation-only Plan is complete on its own, not as a collapsed repair."""

    launcher = _launcher(monkeypatch)
    edit = _calculator_plan()[0]
    refused = {
        "step_number": 2,
        "description": "Inspect the result.",
        "commands": ["ls"],
        "verification": None,
        "rollback": None,
        "expected_files": [],
    }
    _, repairs, messages = _run(
        world, [edit, refused], repair=[{**edit, "verification": None}]
    )

    assert repairs
    assert launcher.requests == []
    assert world.state()["task"] == TaskStatus.FAILED
    assert any("still a single-step plan after repair" in m for m in messages)


@pytest.mark.parametrize("contained", [True, False])
def test_shape_rules_depend_on_the_route(monkeypatch, contained):
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_plan_shape"
        "._contained_verification_route",
        lambda: contained,
    )
    split = split_repaired_single_step_full_lifecycle_plan(_calculator_plan())
    inspected = [s for s in split if s["commands"] == ["rg --files . | sort"]]
    assert len(inspected) == (0 if contained else 1)
    assert [s["step_number"] for s in split] == list(range(1, len(split) + 1))

    complete = single_step_plan_is_complete_for_contained_route
    assert complete(_documentation_plan()) is contained
    # A declared verification keeps its own step.
    assert complete(_documentation_plan("python -m pytest -q")) is False
    # Without file operations there is nothing to deliver.
    assert complete([{**_documentation_plan()[0], "ops": []}]) is False
    assert complete(_documentation_plan() * 2) is False
