"""P51-CORE-26: Task-relevant test source and Repair continuity.

PRODUCT-24 (Task 401) required focused tests.  Discovery read only
``stock/inventory.py``; the existing ``tests/test_inventory.py`` that imports
it never reached Planning, so the second Repair was told that test was "not
editable in this repair: source not materialized" while the Task still
required a test mutation.  The vendored fixture holds the frozen baseline, the
Task, the retained Discovery action and the retained first Repair Plan.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import Project, Session as SessionModel, Task, TaskExecution
from app.models import TaskStatus
from app.services.orchestration.phases.planning_support import (
    _SECOND_REPAIR_VALIDATOR_POLICIES,
    _task1_bootstrap_second_repair_rejection_reasons,
)
from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning.orientation_import_facts import (
    reverse_import_neighbors,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.validator import ValidatorService
from app.services.session.session_inspection_service import (
    get_session_digest_payload,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

FIXTURE = Path(__file__).parent / "fixtures" / "p51_core26_product24.json"
FIXTURE_SHA256 = "100e75176c712b9a69130b3d18e942b3707ece0bd14bb9078e93657518d51267"
CASE = json.loads(FIXTURE.read_text(encoding="utf-8"))
TASK = CASE["task_file_text"].strip()
TEST_PATH = "tests/test_inventory.py"
EXPORTS = "stock/__init__.py"  # re-exports the selected module
NOT_EDITABLE = (
    f"{TEST_PATH} (existing; not editable in this repair: source not materialized)"
)
EDITABLE = f"{TEST_PATH} (existing; editable with append_file or replace_in_file)"


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "project"
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    return root


def _discover(monkeypatch, root: Path, task: str, *actions):
    pending = list(actions)
    events: list[dict] = []
    monkeypatch.setattr(
        rod,
        "run_discovery_stage",
        lambda **_kwargs: rod.execute_discovery_request(
            root, rod.parse_discovery_request(json.dumps(pending.pop(0)))
        ),
    )
    ctx = SimpleNamespace(
        prompt=task,
        task=SimpleNamespace(description=task),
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
        emit_phase_event=lambda _state, _emit, **event: events.append(event),
        materialize=materialize_planner_source_context,
    )
    assert not pending
    support = [
        event["details"]
        for event in events
        if event["details"].get("stage") == "planning_supporting_import_source"
    ]
    return ctx, support


def _shown(materialization) -> dict:
    return {
        path: record
        for path, record in materialization.file_map().items()
        if record.content
    }


def test_fixture_is_the_vendored_evidence():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert (
        hashlib.sha256(CASE["task_file_text"].encode()).hexdigest()
        == CASE["task_file_sha256"]
        == "2dc2a564d6d4f72cf2830dda6823751c184b9baa0c1ebc93a70f2913560e2794"
    )


# --- C1: Task-relevant test source -----------------------------------------


def test_product24_read_supplies_the_existing_test_that_imports_it(
    monkeypatch, tmp_path
):
    files = CASE["baseline_files"]
    root = _project(tmp_path, files)
    ctx, support = _discover(monkeypatch, root, TASK, CASE["discovery_action"])
    shown = _shown(ctx.planner_source_materialization)

    assert set(shown) == {EXPORTS, "stock/inventory.py", TEST_PATH}
    assert shown["stock/inventory.py"].content == files["stock/inventory.py"]
    test_record = shown[TEST_PATH]
    assert test_record.content == files[TEST_PATH]
    assert test_record.truncated is False
    # Supporting evidence only: no expectation and no creation authority.
    assert test_record.expected is False and test_record.creation_authorized is False
    assert support[-1]["required_test_importers"] == [TEST_PATH]
    assert support[-1]["supplied"] == [TEST_PATH]
    # Within the unchanged source budget.
    materialization = ctx.planner_source_materialization
    assert materialization.maximum_total_source_bytes == 5000
    assert materialization.materialized_source_bytes == sum(
        len(files[path]) for path in (EXPORTS, "stock/inventory.py", TEST_PATH)
    )


def test_without_a_test_requirement_no_test_source_is_added(monkeypatch, tmp_path):
    root = _project(tmp_path, CASE["baseline_files"])
    task = TASK.replace(" Add focused tests for the new behavior and", "").replace(
        "run the project tests.", "Run the project tests."
    )
    ctx, support = _discover(monkeypatch, root, task, CASE["discovery_action"])

    assert set(_shown(ctx.planner_source_materialization)) == {
        EXPORTS,
        "stock/inventory.py",
    }
    assert not support


GENERAL = {
    "billing/__init__.py": "",
    "billing/rates.py": "def rate(amount: int) -> int:\n    return amount * 2\n",
    "billing/ledger.py": "def total(values: list[int]) -> int:\n    return sum(values)\n",
    "tests/test_rates.py": (
        "from billing.rates import rate\n\n\n"
        "def test_rate():\n    assert rate(2) == 4\n"
    ),
    "tests/test_ledger.py": (
        "from billing.ledger import total\n\n\n"
        "def test_total():\n    assert total([1, 2]) == 3\n"
    ),
}
GENERAL_TASK = (
    "Make rate round negative amounts up to zero. Add tests for the new "
    "behavior and run the project tests."
)


def test_only_tests_that_import_the_read_source_are_added(monkeypatch, tmp_path):
    root = _project(tmp_path, GENERAL)
    ctx, support = _discover(
        monkeypatch,
        root,
        GENERAL_TASK,
        {"action": "read_file", "path": "billing/rates.py"},
    )

    assert set(_shown(ctx.planner_source_materialization)) == {
        "billing/rates.py",
        "tests/test_rates.py",
    }
    assert support[-1]["required_test_importers"] == ["tests/test_rates.py"]


def test_named_source_gets_its_test_without_a_discovery_action(monkeypatch, tmp_path):
    root = _project(tmp_path, GENERAL)
    ctx, support = _discover(
        monkeypatch,
        root,
        "Update billing/rates.py so rate rounds negative amounts up to zero. "
        "Add tests for the new behavior.",
    )

    shown = _shown(ctx.planner_source_materialization)
    assert shown["billing/rates.py"].expected is True
    assert shown["tests/test_rates.py"].expected is False
    assert "tests/test_ledger.py" not in shown
    assert support[-1]["required_test_importers"] == ["tests/test_rates.py"]


def test_test_source_never_displaces_shown_implementation(monkeypatch, tmp_path):
    files = dict(CASE["baseline_files"])
    files[TEST_PATH] += "\n".join(f"# padding line {n}" for n in range(400)) + "\n"
    root = _project(tmp_path, files)
    ctx, support = _discover(monkeypatch, root, TASK, CASE["discovery_action"])
    shown = _shown(ctx.planner_source_materialization)

    implementation = shown["stock/inventory.py"]
    assert implementation.content == files["stock/inventory.py"]
    assert implementation.truncated is False
    assert ctx.planner_source_materialization.materialized_source_bytes <= 5000
    assert support[-1]["required_test_importers"] == [TEST_PATH]


def test_reverse_import_facts_keep_excluding_tests_by_default(tmp_path):
    root = _project(tmp_path, CASE["baseline_files"])
    tracked = list(CASE["baseline_files"])

    default = reverse_import_neighbors(root, tracked, ["stock/inventory.py"])
    tests = reverse_import_neighbors(
        root, tracked, ["stock/inventory.py"], test_importers=True
    )

    assert default == {"stock/inventory.py": ("stock/__init__.py", "stock/report.py")}
    assert tests == {"stock/inventory.py": (TEST_PATH,)}


# --- C2: the second Repair after the retained first Repair -----------------


def _second_repair_prompt(monkeypatch, tmp_path, *, supply_tests: bool) -> str:
    """The bootstrap-targeted Repair prompt for the retained first Repair Plan."""

    # PRODUCT-24 ran with the deployment repair context (200,000 tokens); CI has
    # no .env, and the unset default renders the compact Repair prompt instead.
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 200_000)
    root = _project(tmp_path, CASE["baseline_files"])
    if not supply_tests:
        monkeypatch.setattr(rod, "required_test_importers", lambda *a, **k: ())
    ctx, _support = _discover(monkeypatch, root, TASK, CASE["discovery_action"])
    plan = CASE["first_repair_plan"]
    output_text = json.dumps(plan, indent=2)
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=output_text,
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        is_first_ordered_task=True,
        source_materialization=ctx.planner_source_materialization,
    )
    # The retained refusal: bootstrap wants the Task's test work.
    assert not verdict.accepted
    assert verdict.details["task1_bootstrap_contract"]["violation_codes"] == [
        "task1_bootstrap_missing_expected_test_files"
    ]
    policy = _SECOND_REPAIR_VALIDATOR_POLICIES["task1_bootstrap_contract"]
    fragments = _task1_bootstrap_second_repair_rejection_reasons(
        retry_state=SimpleNamespace(task1_bootstrap_rejection_contract=None),
        plan_verdict=verdict,
        rejection_text=policy.rejection_template,
    )
    sent: list[str] = []

    class _Captured(Exception):
        pass

    async def capture(prompt, **_kwargs):
        sent.append(prompt)
        raise _Captured

    with pytest.raises(_Captured):
        PlannerService.repair_output(
            SimpleNamespace(invoke_prompt=capture),
            TASK,
            output_text,
            root,
            120,
            logging.getLogger(__name__),
            lambda *a, **k: None,
            reason=f"{policy.retry_reason}: " + "; ".join(fragments),
            rejection_reasons=fragments,
            workspace_has_existing_files=True,
            source_materialization=ctx.planner_source_materialization,
            read_only_observation=ctx.read_only_observation,
        )
    return sent[0]


def test_before_correction_the_required_test_target_was_declared_not_editable(
    monkeypatch, tmp_path
):
    prompt = _second_repair_prompt(monkeypatch, tmp_path, supply_tests=False)

    assert NOT_EDITABLE in prompt
    assert f"### {TEST_PATH}" not in prompt


def test_second_repair_keeps_the_source_fix_and_can_extend_the_existing_test(
    monkeypatch, tmp_path
):
    prompt = _second_repair_prompt(monkeypatch, tmp_path, supply_tests=True)
    fix = CASE["first_repair_plan"][0]["ops"][0]["new"]

    # The retained implementation operation is offered for preservation ...
    assert json.dumps(fix)[1:-1] in prompt
    assert "Keep the source fix and add a test step." in prompt
    assert (
        "Required materialization paths from the rejected plan: stock/inventory.py"
        in prompt
    )
    # ... and the outstanding test work now names an editable, visible target.
    assert EDITABLE in prompt
    assert NOT_EDITABLE not in prompt
    assert f"### {TEST_PATH}" in prompt
    assert "from stock.inventory import low_stock_skus" in prompt
    # The test obligation itself is unchanged.
    assert "Required test work" in prompt


def test_test_mutation_location_is_stated_once(monkeypatch, tmp_path):
    prompt = _second_repair_prompt(monkeypatch, tmp_path, supply_tests=True)

    assert prompt.count("following the existing convention, such as") == 1
    assert (
        "or use write_file at a new path following the existing convention, "
        "such as tests/test_<topic>.py. A new path must not already exist"
    ) in prompt


# --- C4: truthful continuation and retained final Repair evidence ----------


def test_failed_session_digest_does_not_recommend_a_refused_resume(db_session):
    project = Project(name="CORE-26", workspace_path="/tmp/core26")
    db_session.add(project)
    db_session.commit()
    session = SessionModel(
        project_id=project.id,
        name="CORE-26",
        description="test",
        status="failed",
        is_active=False,
        execution_mode="automatic",
        # PRODUCT-24's category (planning_contract_violation) has no action
        # table of its own; this alert reaches the same default table.
        last_alert_message="Task 1 failed in automatic mode: planning stopped",
    )
    task = Task(
        project_id=project.id,
        title="t",
        description="d",
        status=TaskStatus.FAILED,
    )
    db_session.add_all([session, task])
    db_session.commit()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.FAILED,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )
    db_session.add(execution)
    db_session.commit()

    digest = get_session_digest_payload(db_session, session.id)
    assert "Resume from checkpoint" not in digest["next_actions"]
    assert digest["next_actions"][0] == "Open diagnostics"

    # A paused attempt is CANCELLED, not FAILED: Resume is still offered.
    execution.status = TaskStatus.CANCELLED
    session.status = "paused"
    session.last_alert_message = None
    db_session.commit()
    digest = get_session_digest_payload(db_session, session.id)
    assert "Resume from checkpoint" in digest["next_actions"]


def test_final_validator_refusal_keeps_the_last_repair_triplet(tmp_path, monkeypatch):
    from app.tests import test_p43_product02_requested_test_repair_path as p43

    control = tmp_path / "control-state"
    monkeypatch.setattr(
        OrchestrationRunContext,
        "control_state_location",
        property(lambda self: control),
    )
    plan = p43._source_only_plan()
    _root, _ctx, calls, result = p43._run(
        tmp_path, monkeypatch, p43.V17W_TASK, plan, plan
    )

    assert result.get("reason") == p43.TERMINAL_AFTER_REPAIR
    artifacts = sorted(control.rglob("*_failed.json"))
    assert len(artifacts) == 1
    triplet = json.loads(artifacts[0].read_text(encoding="utf-8"))
    assert triplet["arbitration"]["arbitration_action"] == (
        "validator_rejected_after_repair"
    )
    assert any(
        p43.FINDING in reason for reason in triplet["arbitration"]["validation_reasons"]
    )
    assert triplet["repair_prompt"] == calls.repair_prompts[-1]
    assert json.loads(triplet["repaired_plan_raw"]) == plan
