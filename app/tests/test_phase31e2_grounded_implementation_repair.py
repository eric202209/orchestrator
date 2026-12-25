"""Phase 31E-2 grounded implementation-heavy planning repair tests."""

from __future__ import annotations

import json

import pytest

from app.config import settings
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService
from scripts.maintenance.phase31_certification_runner import (
    planner_contract_payload_for_scenario,
)
from scripts.maintenance.phase31_certification_scenarios import scenario_spec


@pytest.fixture(autouse=True)
def _pin_floor_repair_budget(monkeypatch):
    """Phase 32N-1: pin this module to the floor repair-prompt budget.

    The effective budget is now derived from ``PLANNING_REPAIR_CONTEXT_TOKENS``.
    The bounded-limit contract below was written against the 8,000-character
    floor and must keep exercising that bound regardless of what the local
    deployment declares.
    """

    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", None)


def _contract() -> dict:
    return planner_contract_payload_for_scenario(scenario_spec("S1-2"))


def _concrete_s1_2_plan() -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Implement the registered certification endpoint",
            "commands": ["python3 -m py_compile app/main.py"],
            "verification": "python3 -m py_compile app/main.py",
            "rollback": None,
            "expected_files": ["app/main.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "app/main.py",
                    "content": (
                        "from fastapi import FastAPI\n"
                        "\n"
                        "app = FastAPI()\n"
                        "\n"
                        "@app.get('/api/certification/status')\n"
                        "def certification_status():\n"
                        "    return {'status': 'ok', 'certification_stage': '31C'}\n"
                    ),
                }
            ],
        },
        {
            "step_number": 2,
            "description": "Add the registered focused test",
            "commands": ["python3 -m pytest -q tests/test_certification.py"],
            "verification": "python3 -m pytest -q tests/test_certification.py",
            "rollback": None,
            "expected_files": ["tests/test_certification.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "tests/test_certification.py",
                    "content": (
                        "from app.main import certification_status\n"
                        "\n"
                        "\n"
                        "def test_certification_status():\n"
                        "    assert certification_status() == {\n"
                        "        'status': 'ok',\n"
                        "        'certification_stage': '31C',\n"
                        "    }\n"
                    ),
                }
            ],
        },
        {
            "step_number": 3,
            "description": "Run the focused verification suite",
            "commands": ["python3 -m pytest -q"],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": [],
            "ops": [],
        },
    ]


def test_repair_rejects_materialization_outside_registered_inventory(tmp_path):
    plan = _concrete_s1_2_plan()
    plan[0]["ops"].append(
        {
            "op": "write_file",
            "path": "unrelated.py",
            "content": "def unrelated():\n    return True\n",
        }
    )
    plan[0]["expected_files"].append("unrelated.py")

    outcome = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Add the certification endpoint and focused test.",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="new backend API endpoint",
        description="Implement the endpoint in app/main.py and add its test.",
        is_first_ordered_task=True,
        planner_contract=_contract(),
    )

    assert outcome.verdict.status != "accepted"
    assert "unexpected_registered_contract_paths" in outcome.verdict.details


def test_provider_rate_limit_is_not_a_repair_success():
    rate_limit_response = "⚠️ API rate limit reached. Please try again later."

    assert (
        PlannerService._normalize_repair_json_array_output(rate_limit_response) is None
    )
