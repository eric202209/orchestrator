"""Provider-free FTBC tests: Task-1 bootstrap evidence and repair target contract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.task_bootstrap_contract import (
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.validation.validator import ValidatorService

PERMISSIONS = "app/api/v1/endpoints/permissions.py"
ROUTER = "app/api/v1/router.py"
TASK = (
    "Make pending permissions collection available at its public route. "
    "Authenticated clients should be able to GET /api/v1/permissions/pending, "
    "and the doubled /api/v1/permissions/permissions/pending route should not "
    "be exposed."
)

# REENTRY-10 initial Alternative-B operation (new is 23 characters).
ALT_B = {
    "op": "replace_in_file",
    "path": PERMISSIONS,
    "old": '@router.get("/permissions/pending")',
    "new": '@router.get("/pending")',
}


def _seed_product(root: Path) -> None:
    endpoints = root / "app" / "api" / "v1" / "endpoints"
    endpoints.mkdir(parents=True)
    (endpoints / "permissions.py").write_text(
        "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
        '@router.get("/permissions/pending")\n'
        "def list_pending():\n    return []\n\n\n"
        '@router.post("/permissions/check")\n'
        "def check():\n    return {}\n",
        encoding="utf-8",
    )
    (root / "app" / "api" / "v1" / "router.py").write_text(
        "from fastapi import APIRouter\n"
        "from app.api.v1.endpoints import permissions\n\n"
        "api_router = APIRouter()\n"
        "api_router.include_router(\n"
        "    permissions.router,\n"
        '    prefix="/permissions",\n'
        '    tags=["permissions"],\n'
        ")\n",
        encoding="utf-8",
    )
    (root / "app" / "tests").mkdir()
    (root / "app" / "tests" / "test_permissions.py").write_text(
        "def test_placeholder_route():\n    assert True\n", encoding="utf-8"
    )


def _plan(operation: dict[str, Any], path: str = PERMISSIONS) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Fix the doubled permission route",
            "commands": [],
            "verification": f"test -f {path}",
            "rollback": None,
            "expected_files": [path],
            "ops": [operation],
        },
        {
            "step_number": 2,
            "description": "Run the permission tests",
            "commands": ["python -m pytest app/tests/ -k permission -v"],
            "verification": "python -m pytest app/tests/ -k permission -v",
            "rollback": None,
            "expected_files": [],
        },
    ]


def _existing(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def _bootstrap(root: Path, plan: list[dict], planner_contract=None):
    return validate_task1_bootstrap_contract(
        plan=plan,
        task_prompt=TASK,
        existing_files=_existing(root),
        planner_contract=planner_contract,
        require_registered_contract=True,
    )


def _registered(**overrides: Any) -> dict[str, Any]:
    contract = {
        "contract_id": "ST23-PLANNER-001",
        "contract_version": "v1",
        "scenario_id": "S1-3",
        "source_expectation": "SOURCE_PRESENT",
        "test_expectation": "EXPECTED_TEST_NOT_REQUIRED",
        "structural_evidence": [
            "CONTRACT_REGISTERED",
            "SCENARIO_ID_MATCH",
            "SOURCE_EXPECTATION_DECLARED",
            "TEST_EXPECTATION_DECLARED",
        ],
    }
    contract.update(overrides)
    return contract


# ---------------------------------------------------------------------------
# H1 — Task-1 minimum implementation evidence for exact existing-file edits
# ---------------------------------------------------------------------------


def test_reentry10_short_exact_edit_of_existing_source_is_implementation_evidence(
    tmp_path,
):
    _seed_product(tmp_path)

    verdict = _bootstrap(tmp_path, _plan(ALT_B))

    assert verdict.passed, verdict.violation_codes
    assert verdict.contract.minimum_implementation_evidence is True
    # Missing certification facts stay diagnostic; nothing is synthesized.
    evidence = verdict.contract.classification_evidence
    assert evidence["contract_status"] == "missing_registered_contract_facts"
    assert evidence["missing_facts"] == ["CONTRACT_REGISTERED", "SCENARIO_ID_MATCH"]
    assert "CONTRACT_REGISTERED" not in verdict.contract.structural_evidence_used


@pytest.mark.parametrize(
    "old,new",
    [
        ('prefix="/permissions",', 'prefix="",'),
        ('    prefix="/permissions",\n', ""),
    ],
    ids=["prefix_empty", "line_delete"],
)
def test_alternative_a_surgical_forms_are_not_less_admissible(tmp_path, old, new):
    _seed_product(tmp_path)
    operation = {"op": "replace_in_file", "path": ROUTER, "old": old, "new": new}

    verdict = _bootstrap(tmp_path, _plan(operation, ROUTER))

    assert verdict.passed, verdict.violation_codes


@pytest.mark.parametrize(
    "operation",
    [
        # placeholder replacement
        {**ALT_B, "new": "pass  # TODO"},
        # short no-op edit
        {**ALT_B, "old": "return []", "new": "return []"},
        # no exact old anchor
        {"op": "replace_in_file", "path": PERMISSIONS, "new": "x = 1"},
    ],
    ids=["placeholder", "noop", "no_old"],
)
def test_short_edits_without_real_change_still_fail_closed(tmp_path, operation):
    _seed_product(tmp_path)

    verdict = _bootstrap(tmp_path, _plan(operation))

    assert not verdict.passed
    assert (
        "task1_bootstrap_minimum_implementation_evidence_missing"
        in verdict.violation_codes
    )


def test_files_created_by_the_plan_keep_the_stub_length_floor(tmp_path):
    plan = _plan({"op": "write_file", "path": "src/app.py", "content": "x = 1\n"})
    plan[0]["ops"].append(
        {"op": "replace_in_file", "path": "src/app.py", "old": "x = 1", "new": "x = 2"}
    )

    verdict = _bootstrap(tmp_path, plan)

    assert (
        "task1_bootstrap_minimum_implementation_evidence_missing"
        in verdict.violation_codes
    )


# Bootstrap matrix B1–B5, B8 (B6/B7 are traced in the FTBC report).


def test_b1_registered_contract_with_matching_scenario_passes(tmp_path):
    _seed_product(tmp_path)

    verdict = _bootstrap(tmp_path, _plan(ALT_B), _registered())

    assert verdict.passed, verdict.violation_codes
    assert verdict.contract.planner_contract_status == "registered"
    assert verdict.contract.scenario_id == "S1-3"


@pytest.mark.parametrize(
    "overrides,missing",
    [
        ({"contract_id": None}, None),
        ({"scenario_id": "S9-9"}, "SCENARIO_ID_MATCH"),
        ({"contract_id": None, "scenario_id": None}, None),
    ],
    ids=["b2_missing_registration", "b3_scenario_mismatch", "b4_both_missing"],
)
def test_b2_b4_registered_contract_gaps_fail_closed(tmp_path, overrides, missing):
    _seed_product(tmp_path)

    verdict = _bootstrap(tmp_path, _plan(ALT_B), _registered(**overrides))

    assert not verdict.passed
    assert "task1_bootstrap_missing_registered_contract_facts" in (
        verdict.violation_codes
    )
    if missing:
        assert missing in verdict.contract.classification_evidence["missing_facts"]


def test_b5_later_task_does_not_apply_task1_bootstrap(tmp_path):
    _seed_product(tmp_path)
    plan = _plan(ALT_B)

    outcome = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        is_first_ordered_task=False,
    )

    assert "task1_bootstrap_contract" not in outcome.details


def test_b8_contract_identity_is_stable_across_initial_and_repaired_plans(tmp_path):
    _seed_product(tmp_path)
    contract = _registered()
    repaired = _plan({**ALT_B, "new": '@router.get("/pending")  '})

    initial = _bootstrap(tmp_path, _plan(ALT_B), contract)
    after_repair = _bootstrap(tmp_path, repaired, contract)

    assert initial.contract.scenario_id == after_repair.contract.scenario_id == "S1-3"
    assert initial.contract.contract_id == after_repair.contract.contract_id
    assert contract == _registered()


def test_reentry10_reconstruction_moves_boundary_past_bootstrap(tmp_path):
    _seed_product(tmp_path)
    plan = PlannerService.sanitize_common_plan_issues(_plan(ALT_B))

    outcome = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    # The project already has an implementation: nothing is bootstrapped.
    assert "task1_bootstrap_contract" not in outcome.details
    assert not any("bootstrap" in reason.lower() for reason in outcome.reasons)
