"""P46D-05-R2: explicit intent decides required symbols and report delivery.

The lifecycle cases replay the frozen P46D-05-R1 Tasks B and C through the
production Worker, Planning, Validator, Path Authority and Change Set capture.
Only the provider and the Launcher client are scripted.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from app.config import settings
from app.models import LogEntry, Project, Task, TaskExecutionChangeSet, TaskStatus
from app.services.orchestration.planning.repair_faithfulness import (
    check_plan_faithfulness,
    extract_required_symbols,
)
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_MISSING,
    SOURCE_STATUS_NEW,
    materialize_planner_source_context,
)
from app.services.orchestration.validation.completion_symbol_check import (
    check_completion_symbol_presence,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.tasks.service import TaskService
from app.tests.test_p46d04_canonical_lifecycle_reliability import (  # noqa: F401
    _accept,
    _launcher,
    db_session_factory,
    world,
)

FIXTURE = Path(__file__).parent / "fixtures/p46d05_r2/frozen_tasks.json"
FIXTURE_SHA256 = "73362aaf6064aa71efc9208e58696cadc64285fabcdf40af63c1e03eedbec50b"
FROZEN = json.loads(FIXTURE.read_text())
TASK_B, TASK_C = FROZEN["b"], FROZEN["c"]
PUT_REPORT = "Put the explanation in the review report docs/review.md."
REPORT = TASK_B["reference"]["docs/review.md"]


def test_fixture_is_the_frozen_portfolio():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert "as the class description says" in TASK_C["text"]
    assert PUT_REPORT in TASK_B["text"]


# --- Required symbols ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        TASK_C["text"],
        "The class hierarchy is documented. Fix the rounding.",
        "Add class documentation to shifts.py.",
        "Add class API documentation.",
        "Update the behavior so it matches what class Shift says.",
        "Correct the total. The def statement in core.py stays where it is.",
        "Fix the total in class Shift.",
        "Add tests for class Shift.",
        "Add a test for class Shift.",
        "Do not add class ShiftHelper.",
        "Don't create a class named ShiftHelper.",
        # Production Tasks 3 and 4: prose in parentheses is not a signature.
        "mobile.py has no test coverage (confirmed via targeted run: lines 1-9).",
    ],
)
def test_descriptive_prose_requires_no_symbol(text):
    assert extract_required_symbols(text) == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Add class CategoryManager to the module.", ["CategoryManager"]),
        ("Create a new class `Shift` in shifts.py.", ["Shift"]),
        ("Add a class named ShiftPlan.", ["ShiftPlan"]),
        ("Add `class worker` to pool.py.", ["worker"]),
        ("Add class FirstItem, class SecondItem.", ["FirstItem", "SecondItem"]),
        ("Add class FirstItem and class SecondItem.", ["FirstItem", "SecondItem"]),
        ("Keep the existing class ShiftPlan.", ["ShiftPlan"]),
        ("Preserve class ShiftPlan while fixing totals.", ["ShiftPlan"]),
        ("Use this:\n\nclass Shift(Base):\n    pass\n", ["Shift"]),
        ("Implement def utc_now() -> datetime: in time_utils.py.", ["utc_now"]),
        ("Add def slugify to core.py.", ["slugify"]),
        ("Implement slugkit.core.slugify(text: str) -> str.", ["slugify"]),
        ("Add merge(base, other: dict) to core.py.", ["merge"]),
        ("Add collect(*items: str) to core.py.", ["collect"]),
        ("Add an abstract class ShiftPlan.", ["ShiftPlan"]),
        ("Do not add tests. Add class ShiftPlan.", ["ShiftPlan"]),
        ("Refactor without changing totals and add class ShiftPlan.", ["ShiftPlan"]),
    ],
)
def test_explicit_symbol_requests_stay_required(tmp_path, text, expected):
    assert extract_required_symbols(text) == expected

    target = tmp_path / "module.py"
    target.write_text("class Unrelated:\n    pass\n")
    missing = check_completion_symbol_presence(text, ["module.py"], tmp_path)
    assert (missing["passed"], missing["missing"]) == (False, expected)
    target.write_text("".join(f"class {name}:\n    pass\n" for name in expected))
    assert check_completion_symbol_presence(text, ["module.py"], tmp_path)["passed"]


def test_repair_faithfulness_uses_the_same_requirement():
    plan = [{"ops": [{"op": "write_file", "path": "a.py", "content": "x = 1\n"}]}]
    assert check_plan_faithfulness("As the class description says.", plan) == (True, [])
    assert check_plan_faithfulness("Add class ShiftPlan.", plan) == (
        False,
        ["ShiftPlan"],
    )


# --- Report creation authority ---------------------------------------------------


def _status(root, text, path="docs/review.md"):
    context = materialize_planner_source_context(
        root, task_description=text, expected_paths=[path]
    )
    return {item.relative_path: item.status for item in context.files}.get(path)


@pytest.mark.parametrize(
    "text",
    [
        TASK_B["text"],
        PUT_REPORT,
        "Review the code and record your findings in `docs/review.md`.",
        "Explain the delay, then save the summary to docs/review.md.",
    ],
)
def test_placing_findings_in_a_named_report_authorizes_only_that_path(tmp_path, text):
    assert _status(tmp_path, text) == SOURCE_STATUS_NEW
    assert _status(tmp_path, text, "docs/other.md") == SOURCE_STATUS_MISSING


@pytest.mark.parametrize(
    "text",
    [
        "Explain why docs/review.md is out of date.",
        "Compare the code with the explanation in docs/review.md.",
        "Do not put the explanation in docs/review.md.",
        "Operators used to put the summary in docs/review.md.",
        "For example, put the summary in docs/review.md.",
        "Put a link to the guide in docs/review.md.",
        "Put the explanation in the ticket, see docs/review.md.",
    ],
)
def test_mentioned_report_path_is_not_creation_authority(tmp_path, text):
    assert _status(tmp_path, text) == SOURCE_STATUS_MISSING


def test_placement_never_authorizes_source_or_unsafe_paths(tmp_path):
    assert (
        _status(tmp_path, "Put the summary in pkg/core.py.", "pkg/core.py")
        == SOURCE_STATUS_MISSING
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "docs").symlink_to(outside, target_is_directory=True)
    assert _status(root, PUT_REPORT) not in {SOURCE_STATUS_NEW, SOURCE_STATUS_MISSING}
    context = materialize_planner_source_context(
        root, task_description="Put the summary in ../docs/review.md."
    )
    assert not any(item.creation_authorized for item in context.files)


# --- Verification sufficiency ----------------------------------------------------


def _completion(root, text, *, changed=("docs/review.md",), deleted=(), **kwargs):
    for path in changed:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("Findings.\n" if path.endswith(".md") else "x = 1\n")
    verdict = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=[
            {
                "step_number": 1,
                "description": "Write the report.",
                "commands": [],
                "verification": None,
                "expected_files": list(changed),
                "ops": [{"op": "write_file", "path": path} for path in changed],
            }
        ],
        task_prompt=text,
        execution_profile=kwargs.pop("execution_profile", "review_only"),
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": list(changed),
            "change_set": {
                "added_files": list(changed),
                "modified_files": [],
                "deleted_files": list(deleted),
            },
        },
        **kwargs,
    )
    return [r for r in verdict.reasons if "Repair task verification" in r]


def test_report_only_review_needs_no_verification_command(tmp_path):
    assert _completion(tmp_path, TASK_B["text"]) == []


@pytest.mark.parametrize(
    "text, kwargs",
    [
        # Coding work, and review work that changed or removed anything else.
        (TASK_B["text"], {"execution_profile": "full_lifecycle"}),
        (TASK_B["text"], {"changed": ("docs/review.md", "mailrelay/worker.py")}),
        (TASK_B["text"], {"changed": ("docs/other.md",)}),
        (TASK_B["text"], {"deleted": ("README.md",)}),
        (TASK_B["text"], {"workflow_stage": "validate"}),
        # An explicitly requested check that was not performed.
        (TASK_B["text"] + "\nRun: python -m pytest tests -q\n", {}),
        (TASK_B["text"] + "\nRun the existing tests and report the result.\n", {}),
        (TASK_B["text"] + "\nVerify that the existing tests pass.\n", {}),
        (TASK_B["text"] + "\nVerification: `pytest -q`\n", {}),
    ],
)
def test_verification_stays_required_outside_the_report_only_case(
    tmp_path, text, kwargs
):
    assert _completion(tmp_path, text, **kwargs)


# --- Frozen Tasks through the production lifecycle ---------------------------------


def _replay(world, monkeypatch, frozen, plan, *, profile, text=None):  # noqa: F811
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    launcher = _launcher(monkeypatch)
    for name in ("calculator.py", "test_calculator.py"):
        (world.workspace / name).unlink()
    for name, content in frozen["baseline"].items():
        (world.workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (world.workspace / name).write_text(content)
    for args in (["add", "-A"], ["commit", "-qm", "frozen baseline"]):
        subprocess.run(
            ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p", *args],
            cwd=world.workspace,
            check=True,
        )
    with world.factory() as db:
        task = db.get(Task, world.task_id)
        task.title, task.description = frozen["title"], text or frozen["text"]
        task.execution_profile, task.plan_position = profile, 1
        db.commit()

    async def invoke_prompt(prompt, **_kwargs):
        return {"status": "completed", "output": json.dumps(plan)}

    execute_task = world.provider.execute_task

    async def execute(prompt, *args, **kwargs):
        if "READ-ONLY DISCOVERY ONLY" in prompt:
            answer = {"action": "read_file", "path": "README.md"}
            return {"status": "completed", "output": json.dumps(answer)}
        return await execute_task(prompt, *args, **kwargs)

    world.provider.plan = copy.deepcopy(plan)
    world.provider.invoke_prompt = invoke_prompt
    world.provider.execute_task = execute
    world.run()
    with world.factory() as db:
        error = db.get(Task, world.task_id).error_message or ""
        change_set = db.query(TaskExecutionChangeSet).one_or_none()
        changes = change_set and {
            "added": change_set.added_files,
            "modified": change_set.modified_files,
            "deleted": change_set.deleted_files,
        }
    # Nothing reaches the project before a review decision.
    for name, content in frozen["baseline"].items():
        assert (world.workspace / name).read_text() == content
    assert not (world.workspace / "docs").exists()
    return world.state(), error, changes, launcher


def _report_plan(**changes):
    step = {
        "step_number": 1,
        "description": "Write the review report.",
        "commands": [],
        "verification": None,
        "rollback": None,
        "expected_files": ["docs/review.md"],
        "ops": [{"op": "write_file", "path": "docs/review.md", "content": REPORT}],
    }
    return [{**step, **changes}]


def _assert_held(state, error):
    assert (state["task"], state["execution"], error) == (
        TaskStatus.DONE,
        TaskStatus.DONE,
        "",
    )
    assert state["change_set"] == "done"
    assert state["review"]["held_for_review"] is True


def _captured_files(world):  # noqa: F811
    root = Path(os.environ["RUNTIME_ROOT"])
    files = next(root.rglob(f"change-sets/{world.state()['execution_id']}/files"))
    return {
        str(path.relative_to(files)): path.read_text()
        for path in files.rglob("*")
        if path.is_file()
    }


def _mutable_paths(world):  # noqa: F811
    """Mutation grants of the accepted authority the publication gate loads."""

    execution_id = world.state()["execution_id"]
    with world.factory() as db:
        tasks = TaskService(db)
        project = db.get(Project, world.project_id)
        authority = tasks.baselines._load_publication_authority(
            project=project,
            task=db.get(Task, world.task_id),
            change_set=tasks.get_task_execution_change_set(
                task_execution_id=execution_id
            ),
            source_dir=tasks.baselines._change_set_artifact_files_root(
                project, execution_id
            ),
        )["_authority"]
        return {
            grant.path.value
            for grant in authority.grants
            if grant.grant_class.value in {"existing_mutable", "creation_authorized"}
        }


def test_frozen_task_c_reaches_review(world, monkeypatch):  # noqa: F811
    state, error, changes, launcher = _replay(
        world, monkeypatch, TASK_C, TASK_C["plan"], profile="full_lifecycle"
    )
    _assert_held(state, error)
    assert launcher.requests
    assert changes == {
        "added": [],
        "modified": ["shiftplan/shifts.py"],
        "deleted": [],
    }
    assert _captured_files(world) == TASK_C["candidate"]
    assert _mutable_paths(world) == {"shiftplan/shifts.py"}


def test_frozen_task_c_still_needs_its_verification(world, monkeypatch):  # noqa: F811
    state, error, _, _ = _replay(
        world, monkeypatch, TASK_C, TASK_C["plan"][:1], profile="full_lifecycle"
    )
    assert state["task"] == TaskStatus.FAILED
    assert "verification" in error.lower()


@pytest.mark.parametrize(
    "text",
    [
        TASK_B["text"],
        TASK_B["text"].replace(
            PUT_REPORT, "Create docs/review.md with the explanation."
        ),
    ],
    ids=["frozen", "create-wording"],
)
def test_frozen_task_b_report_reaches_review(world, monkeypatch, text):  # noqa: F811
    state, error, changes, launcher = _replay(
        world, monkeypatch, TASK_B, _report_plan(), profile="review_only", text=text
    )
    _assert_held(state, error)
    assert launcher.requests == []
    assert changes == {"added": ["docs/review.md"], "modified": [], "deleted": []}
    assert _captured_files(world) == {"docs/review.md": REPORT}
    assert _mutable_paths(world) == {"docs/review.md"}

    assert _accept(world).status_code == 200
    assert (world.workspace / "docs/review.md").read_text() == REPORT
    for name, content in TASK_B["baseline"].items():
        assert (world.workspace / name).read_text() == content


@pytest.mark.parametrize(
    "plan, refusal",
    [
        (
            _report_plan(
                ops=_report_plan()[0]["ops"]
                + [{"op": "write_file", "path": "docs/extra.md", "content": "More.\n"}],
                expected_files=["docs/review.md", "docs/extra.md"],
            ),
            "must not mutate files or directories",
        ),
        (
            _report_plan(
                ops=_report_plan()[0]["ops"]
                + [
                    {
                        "op": "replace_in_file",
                        "path": "mailrelay/worker.py",
                        "old": "<",
                        "new": "<=",
                    }
                ],
                expected_files=["docs/review.md", "mailrelay/worker.py"],
            ),
            "mutates app source assets",
        ),
        (
            _report_plan(commands=['grep -n "attempt" mailrelay/worker.py']),
            "planning_invalid_commands_after_repair",
        ),
        (_report_plan(ops=[], expected_files=[]), "without runnable commands"),
    ],
    ids=["extra-report", "implementation", "inspection-command", "empty-step"],
)
def test_wrong_review_plans_are_still_refused(
    world, monkeypatch, plan, refusal  # noqa: F811
):
    state, error, changes, launcher = _replay(
        world, monkeypatch, TASK_B, plan, profile="review_only"
    )
    assert state["task"] == TaskStatus.FAILED
    with world.factory() as db:
        logged = " ".join(str(row.log_metadata) for row in db.query(LogEntry).all())
    assert refusal in error + logged
    assert launcher.requests == []
    assert not any((changes or {}).values())
