"""P50-CORE-10 upstream continuity and contract consolidation (provider-free).

``fixtures/p50_core10`` retains the P50-EVAL-09 project, responses and repair
prompt. Replays use them unchanged: the historical repaired Plan stays refused.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import LogEntry, Task, TaskStatus
from app.services.orchestration.phases.planning_plan_shape import (
    malformed_verification_reasons,
)
from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.tests.test_p46d04_canonical_lifecycle_reliability import (  # noqa: F401
    _launcher,
    db_session_factory,
    world,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

RETAINED = json.loads(
    (Path(__file__).parent / "fixtures/p50_core10/eval09_inventory.json").read_text()
)
TASK = RETAINED["task"]
CAPABILITY = "## EXECUTION CAPABILITY CONTRACT"
ARTIFACT_TASK = (
    "Create a status report artifact in reports/status.md. This is an "
    "artifact-only deliverable; do not create source code."
)
STALE = "stale_replace: replace_in_file.old_text is absent from the current source"
STALE_STEP = "replace_in_file old text not found in workspace in steps [1]"


def _response(index):
    text = RETAINED["responses"][index].strip()
    return json.loads(re.sub(r"\A```json\n|\n```\Z", "", text))


def _write(root: Path, files: dict[str, str]) -> Path:
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    return root


@pytest.fixture
def project(tmp_path):
    return _write(tmp_path / "project", RETAINED["files"])


class _Captured(BaseException):
    pass


def _inventory_source(project_dir):
    return materialize_planner_source_context(
        project_dir,
        task_description=TASK,
        expected_paths=("inventory/service.py",),
        supporting_paths=("inventory/models.py",),
    )


# --- A. Contract coverage --------------------------------------------------------

VARIANTS = {
    "stale": ([STALE_STEP, STALE], {}, "Stale replace repair mode."),
    "stale_compact_retry": (
        [STALE_STEP, STALE],
        {"_compact_no_output_retry": True},
        "Stale replace repair mode.",
    ),
    "general": (["missing required field"], {}, "Repair the plan, not the task."),
    "compact_retry": (
        ["missing required field"],
        {"_compact_no_output_retry": True},
        "Repair this invalid plan into one to four executable steps.",
    ),
    "compact_observation": (
        ["missing required field"],
        {
            "_compact_no_output_retry": True,
            "guidance_block": "## READ-ONLY OBSERVATION\naction: read_file",
        },
        "Keep source materialization separate from the advisory observation.",
    ),
    "verification_only": (
        ["Verification/review plan mutates app source assets"],
        {},
        "Verification-only repair mode.",
    ),
    "command_shape": (
        ["unsupported_step_command: rg --files"],
        {},
        "Repair the plan, not the task.",
    ),
}


# --- Source materialization ------------------------------------------------------


# --- B. Representation -----------------------------------------------------------


def _step(verification):
    return {
        "step_number": 1,
        "description": "Edit",
        "commands": [],
        "verification": verification,
        "rollback": None,
        "expected_files": ["calculator.py"],
        "ops": [
            {
                "op": "replace_in_file",
                "path": "calculator.py",
                "old": "    return 1\n",
                "new": "    return 2\n",
            }
        ],
    }


@pytest.mark.parametrize("value", ["python -m pytest -q", None, "", [], {}])
def test_string_null_and_empty_values_are_not_malformed(value):
    assert malformed_verification_reasons([_step(value)]) == []


def _run_world(world, plan, repair=None):  # noqa: F811
    repairs = []

    async def invoke_prompt(prompt, **_kwargs):
        repairs.append(prompt)
        return {"status": "completed", "output": json.dumps(repair or plan)}

    world.provider.plan = plan
    world.provider.invoke_prompt = invoke_prompt
    world.run()
    with world.factory() as db:
        task = db.get(Task, world.task_id)
        return (
            repairs,
            task.error_message or "",
            [row.message for row in db.query(LogEntry).all()],
        )


LIST_VALUE = [{"command": "cd /elsewhere && python -m pytest -q"}]


@pytest.mark.parametrize("multi_step", [False, True])
def test_malformed_verification_uses_the_one_existing_repair(
    world, monkeypatch, multi_step  # noqa: F811
):
    """A multi-step Plan used to lose the check silently; now it is repaired."""

    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    launcher = _launcher(monkeypatch)
    plan = [_step(LIST_VALUE)]
    if multi_step:
        verify = {**_step("python -m pytest -q test_calculator.py"), "ops": []}
        plan.append({**verify, "step_number": 2, "expected_files": []})
    valid = world.provider.plan
    repairs, _error, _messages = _run_world(world, plan, repair=valid)

    assert len(repairs) == 1
    assert "step 1 verification is a JSON list" in repairs[0]
    assert launcher.requests
    assert world.state()["review"]["held_for_review"] is True


def test_malformed_verification_after_repair_is_a_shape_failure(
    world, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    launcher = _launcher(monkeypatch)
    repairs, error, messages = _run_world(world, [_step(LIST_VALUE)])

    assert len(repairs) == 1
    assert launcher.requests == []
    assert world.state()["task"] == TaskStatus.FAILED
    assert "verification is a JSON list" in error
    assert not any("escaped the task workspace" in text for text in messages)


@pytest.mark.parametrize(
    "verification",
    [
        "cd /etc && python -m pytest -q",
        'python -c "from calculator import value; assert value() == 2"',
    ],
)
def test_a_check_outside_the_contained_route_never_runs(
    world, monkeypatch, verification  # noqa: F811
):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    launcher = _launcher(monkeypatch)
    repairs, _error, _messages = _run_world(world, [_step(verification)])

    # The Engine runs the project's own test of the changed file instead.
    assert repairs == []
    requests = [json.loads(request.code) for request in launcher.requests]
    assert requests and "/etc" not in str(requests)
    assert {request["tool"] for request in requests} <= {"pytest", "compileall"}


# --- C. Acquisition continuity ---------------------------------------------------


def _discover(monkeypatch, root, task, *actions):
    """Run the production Discovery loop on scripted actions."""

    pending = list(actions)
    decisions = []

    def stage(**_kwargs):
        return rod.execute_discovery_request(
            root, rod.parse_discovery_request(json.dumps(pending.pop(0)))
        )

    def record(_state, _emit, **event):
        decisions.append(event["details"])

    monkeypatch.setattr(rod, "run_discovery_stage", stage)
    ctx = SimpleNamespace(
        prompt=task,
        planner_contract=None,
        emit_live=None,
        orchestration_state=SimpleNamespace(project_dir=str(root), project_context=""),
        read_only_observation=None,
        read_only_observations=(),
        planner_source_materialization=None,
    )
    rod.prepare_discovery_context(
        ctx=ctx,
        planning_timeout_seconds=30,
        extract_structured_text=str,
        planner_service=None,
        emit_phase_event=record,
        materialize=materialize_planner_source_context,
    )
    assert not pending
    return ctx.planner_source_materialization.file_map(), decisions


def test_complete_read_of_another_file_does_not_stand_in_for_the_target(
    monkeypatch, project
):
    files, decisions = _discover(monkeypatch, project, TASK, _response(0))

    assert files["inventory/models.py"].content
    target = files["inventory/service.py"]
    assert target.content == RETAINED["files"]["inventory/service.py"]
    # Supporting evidence only, and no extra Discovery action.
    assert target.expected is False and target.creation_authorized is False
    assert decisions[-1]["discovery_actions_used"] == 1


def _unrelated(tmp_path, tests):
    files = {
        "shop/__init__.py": "",
        "shop/cart.py": "class Cart:\n    total = 0\n",
        "shop/tax.py": "RATE = 2\n",
        **tests,
    }
    return _write(tmp_path / "shop", files)


CART_TEST = (
    "from shop.cart import Cart\n\n\ndef test_cart():\n    assert Cart.total == 0\n"
)
TAX_TEST = "from shop.tax import RATE\n\n\ndef test_rate():\n    assert RATE == 2\n"
CHANGE = "Change the rounding behavior of totals."


@pytest.mark.parametrize(
    ("tests", "task", "read", "shown"),
    [
        # An unrelated project gets the same continuity.
        (
            {"tests/test_cart.py": CART_TEST},
            CHANGE,
            "shop/tax.py",
            {"shop/tax.py", "shop/cart.py"},
        ),
        # Reading the target itself is already sufficient.
        ({"tests/test_cart.py": CART_TEST}, CHANGE, "shop/cart.py", {"shop/cart.py"}),
        # Several tested modules do not say which one the Task needs.
        (
            {"tests/test_cart.py": CART_TEST, "tests/test_tax.py": TAX_TEST},
            CHANGE,
            "shop/tax.py",
            {"shop/tax.py"},
        ),
        # Without tests nothing is known.
        ({}, CHANGE, "shop/tax.py", {"shop/tax.py"}),
    ],
    ids=["unread-target", "target-read", "ambiguous", "no-tests"],
)
def test_only_one_unshown_known_target_is_added(
    monkeypatch, tmp_path, tests, task, read, shown
):
    root = _unrelated(tmp_path, tests)
    files, decisions = _discover(
        monkeypatch, root, task, {"action": "read_file", "path": read}
    )
    assert {path for path, item in files.items() if item.content} == shown
    assert decisions[-1]["discovery_actions_used"] == 1


def test_an_empty_search_still_spends_the_second_action(monkeypatch, project):
    files, decisions = _discover(
        monkeypatch,
        project,
        TASK,
        {"action": "search_text", "query": "no_such_name", "paths": ["."]},
        {"action": "read_file", "path": "inventory/models.py"},
    )
    assert decisions[-1]["discovery_actions_used"] == 2
    assert files["inventory/service.py"].content


def test_a_large_target_stays_within_the_existing_bounds(monkeypatch, project):
    with (project / "inventory/service.py").open("a") as handle:
        handle.write(
            "".join(f"\n\ndef helper_{i}():\n    return {i}\n" for i in range(900))
        )
    files, decisions = _discover(monkeypatch, project, TASK, _response(0))
    assert files["inventory/service.py"].truncated is True
    assert sum(item.included_prompt_length for item in files.values()) <= 5000
    assert decisions[-1]["discovery_actions_used"] == 1


# --- D. Historical response replay ------------------------------------------------


@pytest.fixture
def inventory_world(world):  # noqa: F811
    """The retained EVAL-09 project and Task in the production Worker harness."""

    import subprocess

    for name in ("calculator.py", "test_calculator.py"):
        (world.workspace / name).unlink()
    _write(world.workspace, RETAINED["files"])
    shutil.rmtree(world.workspace / "__pycache__", ignore_errors=True)
    for args in (
        ["add", "-A"],
        ["-c", "user.email=p@example.invalid", "-c", "user.name=p"]
        + ["commit", "-qm", "inventory"],
    ):
        subprocess.run(["git", *args], cwd=world.workspace, check=True)
    with world.factory() as db:
        task = db.get(Task, world.task_id)
        task.title, task.description = "Add Inventory.transfer_stock", TASK
        db.commit()
    return world


def _replay(world, monkeypatch, *answers):  # noqa: F811
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    launcher = _launcher(monkeypatch)
    planning = {"prompts": []}
    pending = list(answers)
    world.evaluator_calls = []

    async def execute_task(prompt, **_kwargs):
        if "READ-ONLY DISCOVERY ONLY" in prompt:
            return {"status": "completed", "output": RETAINED["responses"][0]}
        if "independent QA evaluator" in prompt:
            world.evaluator_calls.append(_kwargs)
            return {"status": "completed", "output": "[]"}
        planning["prompts"].append(prompt)
        return {"status": "completed", "output": pending.pop(0)}

    world.provider.execute_task = execute_task
    world.provider.invoke_prompt = execute_task
    world.run()
    with world.factory() as db:
        error = db.get(Task, world.task_id).error_message or ""
    return launcher, planning["prompts"], error


def test_historical_answers_are_still_refused_for_their_actual_cause(
    inventory_world, monkeypatch
):
    """Historical: workspace escape. Corrected: the malformed field itself."""

    launcher, prompts, error = _replay(
        inventory_world,
        monkeypatch,
        *RETAINED["responses"][1:],
        RETAINED["responses"][-1],
    )
    assert len(prompts) == 3
    service = RETAINED["files"]["inventory/service.py"].strip()
    assert service in prompts[0]
    assert service in prompts[1]
    assert launcher.requests == []
    assert inventory_world.state()["task"] == TaskStatus.FAILED
    assert "step 1 verification is a JSON list" in error


def test_scripted_valid_plan_reaches_contained_verification(
    inventory_world, monkeypatch
):
    """Scripted, not a model answer: it shows only that the path is open.

    P50-CORE-11: Completion observes the requested method in its class instead
    of refusing it, and the candidate is retained for review, not published.
    P50-CORE-13: the method is a definition, not a review claim; the existing
    tests alone hold the candidate, and no evaluator is invoked for it.
    """

    (step,) = _response(2)
    valid = [
        {**step, "commands": [], "verification": None},
        {
            "description": "Run the project tests",
            "commands": ["python -m pytest -q tests"],
            "verification": "python -m pytest -q tests",
            "expected_files": [],
        },
    ]
    launcher, prompts, error = _replay(
        inventory_world, monkeypatch, RETAINED["responses"][1], json.dumps(valid)
    )
    assert len(prompts) == 2
    assert launcher.requests
    with inventory_world.factory() as db:
        messages = [row.message for row in db.query(LogEntry).all()]
    assert "[ORCHESTRATION] Step 2 completed successfully" in messages
    state = inventory_world.state()
    assert state["task"] == TaskStatus.DONE, error
    review = state["review"]
    assert review["held_for_review"] is True
    assert review["verification_insufficient"] is True
    behavior = review["task_behavior_verification"]
    assert behavior["status"] == "existing_tests_only"
    assert "class member" not in behavior["limitation"]
    assert "evaluator_verdict" not in review
    assert inventory_world.evaluator_calls == []
    published = (inventory_world.workspace / "inventory/service.py").read_text()
    assert published == RETAINED["files"]["inventory/service.py"]
