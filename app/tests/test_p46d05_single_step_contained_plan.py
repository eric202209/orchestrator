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
    assert [step["step_number"] for step in steps] == [1]
    assert steps[0]["ops"] == _calculator_plan()[0]["ops"]
    assert steps[0]["verification"] == _calculator_plan()[0]["verification"]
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


def test_a_bare_edit_is_checked_by_the_engine_and_held(
    world, monkeypatch  # noqa: F811
):
    """A correct edit is not sent back because the answer names no check."""

    launcher = _launcher(monkeypatch)
    steps, repairs, _ = _run(world, [{**_calculator_plan()[0], "verification": None}])

    assert repairs == []
    assert any("pytest" in str(step.get("verification")) for step in steps)
    assert launcher.requests
    _assert_held_for_review(world)


def test_model_requested_inspection_is_left_out_and_never_run(
    world, monkeypatch  # noqa: F811
):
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
    steps, repairs, _ = _run(world, [inspect, edit])

    _assert_held_for_review(world)
    assert repairs == []
    assert "rg --files" not in json.dumps(steps)
    assert launcher.requests
    assert {json.loads(request.code)["tool"] for request in launcher.requests} <= {
        "pytest",
        "compileall",
    }
