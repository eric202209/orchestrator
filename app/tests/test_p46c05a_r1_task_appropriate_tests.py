"""P46C-05A-R1: the Task decides whether tests must be written.

Phase 12U made a first ordered Task in a project without tests write some when
its Plan paired source with another artifact (``mixed_task_code_component``), or
when its text mentioned tests at all.  These tests use Plan admission and, once, the whole product route.
"""

from __future__ import annotations

import json

import pytest

from app.models import Task, TaskStatus
from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.validation.validator import ValidatorService
from app.tests import test_p46c01_c3_planning_circuit_breaker as c3
from app.tests.test_p44_core01_typed_refusal_routing import c2_env  # noqa: F401
from app.tests.test_phase12j_task1_bootstrap_contract import _planner_contract

product = c3.product

MISSING_TESTS = "task1_bootstrap_missing_expected_test_files"
README = ("README.md", "# Demo\n\nCall add to sum two numbers.\n")
TEST = (
    "tests/test_calc.py",
    "from pkg.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
)
PYTHON = ("pkg/calc.py", "def add(left, right):\n    return left + right\n")
SCRIPT = ("src/math.js", "export function add(a, b) {\n  return a + b;\n}\n")
COMPILE = "python -m py_compile pkg/calc.py"
PYTEST = "python -m pytest -q tests"
LANGUAGES = pytest.mark.parametrize(
    ("source", "check"),
    [(PYTHON, COMPILE), (SCRIPT, "npm run build")],
    ids=["python", "javascript"],
)


def _plan(*files, check):
    return [
        {
            "step_number": 1,
            "description": "Implement the requested change",
            "ops": [
                {"op": "write_file", "path": path, "content": content}
                for path, content in files
            ],
            "commands": [],
            "verification": check,
            "rollback": None,
            "expected_files": [path for path, _ in files],
        }
    ]


def _admit(root, task, plan, *, first=True, **extra):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=task,
        title="Addition helper",
        description=task,
        execution_profile="full_lifecycle",
        project_dir=root,
        is_first_ordered_task=first,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
        **extra,
    )


def _bootstrap(verdict):
    """The contract must have run; otherwise the case proves nothing."""

    return verdict.details["task1_bootstrap_contract"]


@LANGUAGES
@pytest.mark.parametrize(
    "suffix",
    [
        "",
        " Do not add tests.",
        " No tests.",
        " Deliver it without tests.",
        " Keep the existing tests passing.",
        " Verify with python -m pytest -q.",
    ],
)
def test_source_with_readme_does_not_imply_test_writing(
    tmp_path, source, check, suffix
):
    task = f"Implement an add function in {source[0]}.{suffix}"

    verdict = _admit(tmp_path, task, _plan(source, README, check=check))

    assert _bootstrap(verdict)["bootstrap_task_type"] == "MIXED"
    assert _bootstrap(verdict)["violation_codes"] == []
    assert verdict.accepted, verdict.reasons


@pytest.mark.parametrize("files", [(PYTHON,), (PYTHON, README)])
def test_task_order_does_not_create_the_requirement(tmp_path, files):
    task = "Implement an add function in pkg/calc.py."
    plan = _plan(*files, check=COMPILE)

    first = _admit(tmp_path, task, plan)
    later = _admit(tmp_path, task, plan, first=False)

    assert (first.accepted, later.accepted) == (True, True), first.reasons


@LANGUAGES
@pytest.mark.parametrize(
    "request_text", ["Add regression tests.", "Deliver the helper with unit tests."]
)
def test_requested_tests_remain_required(tmp_path, source, check, request_text):
    task = f"Implement an add function in {source[0]}. {request_text}"

    verdict = _admit(tmp_path, task, _plan(source, README, check=check))

    assert not verdict.accepted
    assert _bootstrap(verdict)["violation_codes"] == [MISSING_TESTS]


def test_running_existing_tests_does_not_satisfy_a_request_for_new_ones(tmp_path):
    existing = tmp_path / "tests/test_existing.py"
    existing.parent.mkdir()
    existing.write_text("def test_existing():\n    assert True\n", encoding="utf-8")
    task = "Implement an add function in pkg/calc.py. Add regression tests."

    refused = _admit(tmp_path, task, _plan(PYTHON, README, check=PYTEST))
    admitted = _admit(tmp_path, task, _plan(PYTHON, README, TEST, check=PYTEST))

    assert _bootstrap(refused)["violation_codes"] == [MISSING_TESTS]
    assert admitted.accepted, admitted.reasons


def test_declared_planner_contract_still_outranks_the_task_text(tmp_path):
    """A registered policy that demands tests is kept, and its conflict shows."""

    task = "Implement an add function in pkg/calc.py. Do not add tests."

    verdict = _admit(
        tmp_path,
        task,
        _plan(PYTHON, README, check=COMPILE),
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    assert not verdict.accepted
    assert MISSING_TESTS in _bootstrap(verdict)["violation_codes"]


def test_contained_route_still_refuses_javascript_for_its_check_only(
    tmp_path, c2_env  # noqa: F811
):
    """No test is demanded; the route still cannot run a JavaScript check."""

    task = "Implement an add function in src/math.js. Do not add tests."

    verdict = _admit(tmp_path, task, _plan(SCRIPT, README, check="npm run build"))

    assert _bootstrap(verdict)["violation_codes"] == []
    assert not verdict.accepted
    assert all("unsupported_verification_command" in r for r in verdict.reasons)


@pytest.mark.parametrize(
    ("request_text", "status"),
    [("Do not add tests.", TaskStatus.DONE), ("Add tests.", TaskStatus.FAILED)],
)
def test_first_task_through_the_product_route(
    product, monkeypatch, request_text, status
):
    """Dispatch, Planning, admission, execution and completion; no tests exist."""

    c3._git(product.workspace, "rm", "-rq", "tests")
    identity = ("-c", "user.email=r1@example.invalid", "-c", "user.name=R1")
    c3._git(product.workspace, *identity, "commit", "-qm", "no tests")
    task = product.db.get(Task, product.task_id)
    task.title = "Title helper"
    task.description = (
        "Implement a title_case(text) function in the new file "
        f"textkit/titles.py. {request_text}"
    )
    task.template_id = None
    product.db.commit()
    assert task.plan_position == 1
    source = "def title_case(text):\n    return text.title()\n"
    plan = _plan(
        ("textkit/titles.py", source),
        ("README.md", "# Textkit\n\nUse title_case to capitalize words.\n"),
        check="python -m py_compile textkit/titles.py",
    )
    monkeypatch.setattr(c3, "_maintenance_plan", lambda _fix: plan)

    attempt = product.attempt()

    assert attempt.status is status, attempt.metadata[-6:]
    assert c3._reached_execution(attempt) is (status is TaskStatus.DONE)
    assert (MISSING_TESTS in json.dumps(attempt.metadata)) is (
        status is TaskStatus.FAILED
    )
