"""P46D-03 red-first coverage for explicit new-test-file requirements."""

from __future__ import annotations

from pathlib import Path

from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.planning.prompt_contracts import (
    render_required_test_work,
)
from app.services.orchestration.planning.repair_prompts import (
    _build_requested_test_target_guidance,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    BootstrapTaskType,
    EXPECTED_TEST_REASON_EXPLICIT_CODE_TEST_INTENT,
    _expected_test_reason,
    explicit_test_writing_requirement,
    requirement_satisfying_test_paths,
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.validation.validator import ValidatorService


TASK = (
    "The invoice report for one line with a unit price of 1015 cents, quantity "
    "1 and a 10% discount shows TOTAL 9.13, but the correct total is 9.14. "
    "Other discounted invoices are sometimes one cent short as well. Find and "
    "fix the root cause of this rounding error. Amounts must stay in integer "
    "cents.\n\n"
    "Add focused regression tests for the corrected behaviour in a new test "
    "file under tests/.\n\n"
    "Acceptance: python -m pytest tests/test_invoice_acceptance.py -q"
)
GENERAL_TEST_TASK = (
    "Fix the invoice rounding defect while keeping amounts in integer cents. "
    "Add focused regression tests for the corrected behaviour."
)
EXISTING_TEST_TASK = (
    "Fix the invoice rounding defect and modify the existing test file "
    "tests/test_invoice_acceptance.py to cover the corrected behaviour."
)
RUN_ONLY_TASK = (
    "Fix the invoice rounding defect while keeping amounts in integer cents. "
    "Run the existing tests."
)
NO_TEST_TASK = (
    "Fix the invoice rounding defect while keeping amounts in integer cents. "
    "Do not add or modify tests."
)
SOURCE_ONLY_TASK = "Fix the invoice rounding defect in invoicecalc/money.py."
DOC_ONLY_TASK = "Document the invoice rounding rule in README.md."
MIXED_SOURCE_DOC_TASK = (
    "Fix the invoice rounding defect in invoicecalc/money.py and document the "
    "integer-cent rule in README.md."
)
EXISTING_TEST = "def test_existing_acceptance():\n    assert True\n"
MONEY_SOURCE = (
    "def apply_discount(cents, percent):\n    return cents - (cents * percent // 100)\n"
)


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "invoicecalc"
    (root / "invoicecalc").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "invoicecalc" / "money.py").write_text(MONEY_SOURCE, encoding="utf-8")
    (root / "README.md").write_text(
        "Invoice rounding uses integer cents.\n", encoding="utf-8"
    )
    (root / "tests" / "test_existing.py").write_text(EXISTING_TEST, encoding="utf-8")
    (root / "tests" / "test_invoice_acceptance.py").write_text(
        EXISTING_TEST, encoding="utf-8"
    )
    return root


def _plan(test_path: str, *, operation: str = "append_file") -> list[dict]:
    test_op = {
        "op": operation,
        "path": test_path,
        "content": "\n\ndef test_rounding_regression():\n    assert True\n",
    }
    return [
        {
            "step_number": 1,
            "description": "Fix integer-cent discount rounding",
            "commands": [],
            "verification": "python -m py_compile invoicecalc/money.py",
            "rollback": None,
            "expected_files": ["invoicecalc/money.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "invoicecalc/money.py",
                    "old": "return cents - (cents * percent // 100)",
                    "new": "return cents - round(cents * percent / 100)",
                }
            ],
        },
        {
            "step_number": 2,
            "description": "Add focused regression tests in the requested file",
            "commands": [],
            "verification": f"python -m pytest {test_path} -q",
            "rollback": None,
            "expected_files": [test_path],
            "ops": [test_op],
        },
    ]


def _validate(root: Path, plan: list[dict]):
    return ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt=TASK,
        execution_profile="implementation",
        project_dir=root,
        title=TASK,
        description=TASK,
        is_first_ordered_task=False,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )


def test_exact_task_requirement_is_new_file_specific():
    requirement = explicit_test_writing_requirement(TASK)

    assert requirement.required is True
    assert requirement.new_file_required is True
    assert (
        explicit_test_writing_requirement(GENERAL_TEST_TASK).new_file_required is False
    )
    assert explicit_test_writing_requirement(EXISTING_TEST_TASK).required is False
    assert explicit_test_writing_requirement(RUN_ONLY_TASK).required is False
    assert explicit_test_writing_requirement(NO_TEST_TASK).required is False


def test_new_file_requirement_uses_baseline_path_existence_not_operation_name():
    existing = {"tests/test_invoice_acceptance.py", "tests/test_existing.py"}

    assert (
        requirement_satisfying_test_paths(
            ["tests/test_invoice_acceptance.py"], TASK, existing_paths=existing
        )
        == []
    )
    assert requirement_satisfying_test_paths(
        ["tests/test_new_rounding.py"], TASK, existing_paths=existing
    ) == ["tests/test_new_rounding.py"]


def test_new_file_requirement_rejects_unrelated_new_non_test_file(tmp_path):
    root = _workspace(tmp_path)

    verdict = _validate(root, _plan("docs/rounding-notes.md", operation="write_file"))

    assert verdict.status != "accepted"
    assert any("new test file" in reason.lower() for reason in verdict.reasons)


def test_explicit_new_file_creation_is_accepted(tmp_path):
    root = _workspace(tmp_path)

    verdict = _validate(
        root, _plan("tests/test_rounding_regression.py", operation="write_file")
    )

    assert verdict.status == "accepted", verdict.reasons
    assert verdict.details["requested_test_deliverable"] == {
        "requested": True,
        "new_file_required": True,
        "test_mutation_paths": ["tests/test_rounding_regression.py"],
        "code": None,
    }
    assert "accepted_path_authority" in verdict.details
    assert (root / "tests/test_invoice_acceptance.py").read_text(
        encoding="utf-8"
    ) == EXISTING_TEST
    assert not (root / "tests/test_rounding_regression.py").exists()


def test_general_test_requirement_accepts_existing_test_modification(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan("tests/test_existing.py")
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt=GENERAL_TEST_TASK,
        execution_profile="implementation",
        project_dir=root,
        title=GENERAL_TEST_TASK,
        description=GENERAL_TEST_TASK,
        is_first_ordered_task=False,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert verdict.status == "accepted", verdict.reasons
    assert "new_file_required" not in verdict.details["requested_test_deliverable"]


def test_general_test_requirement_accepts_new_test_file(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan("tests/test_rounding_regression.py", operation="write_file")
    plan[1]["description"] = "Add focused regression tests in a new file"
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt=GENERAL_TEST_TASK,
        execution_profile="implementation",
        project_dir=root,
        title=GENERAL_TEST_TASK,
        description=GENERAL_TEST_TASK,
        is_first_ordered_task=False,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert verdict.status == "accepted", verdict.reasons


def test_explicit_existing_test_modification_and_run_only_tasks_are_not_new_file_requirements(
    tmp_path,
):
    root = _workspace(tmp_path)
    for task in (EXISTING_TEST_TASK, RUN_ONLY_TASK, NO_TEST_TASK, SOURCE_ONLY_TASK):
        verdict = ValidatorService.validate_plan(
            _plan("tests/test_existing.py"),
            output_text="[]",
            task_prompt=task,
            execution_profile="implementation",
            project_dir=root,
            title=task,
            description=task,
            is_first_ordered_task=False,
            execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
        )
        assert verdict.status == "accepted", (task, verdict.reasons)


def test_first_ordered_task_uses_same_new_file_requirement(tmp_path):
    root = _workspace(tmp_path)
    existing_files = {
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    }

    rejected = validate_task1_bootstrap_contract(
        plan=_plan("tests/test_invoice_acceptance.py"),
        task_prompt=TASK,
        existing_files=existing_files,
    )
    accepted = validate_task1_bootstrap_contract(
        plan=_plan("tests/test_rounding_regression.py", operation="write_file"),
        task_prompt=TASK,
        existing_files=existing_files,
    )

    assert rejected.passed is False
    assert accepted.passed is True, accepted.violation_codes
    assert (
        _expected_test_reason(
            bootstrap_task_type=BootstrapTaskType.SOURCE_CODE,
            task_prompt=TASK,
            existing_files=existing_files,
        )
        == EXPECTED_TEST_REASON_EXPLICIT_CODE_TEST_INTENT
    )


def test_registered_generated_test_contract_also_requires_a_new_path(tmp_path):
    root = _workspace(tmp_path)
    existing_files = {
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    }
    planner_contract = {
        "contract_id": "ST23-PLANNER-001",
        "contract_version": "v1",
        "scenario_id": "S1-2",
        "source_expectation": "SOURCE_MATERIALIZED",
        "test_expectation": "EXPECTED_TEST_GENERATED",
        "structural_evidence": [
            "CONTRACT_REGISTERED",
            "SCENARIO_ID_MATCH",
            "SOURCE_EXPECTATION_DECLARED",
            "TEST_EXPECTATION_DECLARED",
        ],
    }

    rejected = validate_task1_bootstrap_contract(
        plan=_plan("tests/test_existing.py"),
        task_prompt=SOURCE_ONLY_TASK,
        existing_files=existing_files,
        planner_contract=planner_contract,
        require_registered_contract=True,
    )
    accepted = validate_task1_bootstrap_contract(
        plan=_plan("tests/test_rounding_regression.py", operation="write_file"),
        task_prompt=SOURCE_ONLY_TASK,
        existing_files=existing_files,
        planner_contract=planner_contract,
        require_registered_contract=True,
    )

    assert rejected.passed is False
    assert accepted.passed is True, accepted.violation_codes


def test_planning_prompt_and_repair_preserve_new_file_requirement(tmp_path):
    prompt = render_required_test_work(TASK)
    guidance = _build_requested_test_target_guidance(
        task_description=TASK,
        project_dir=_workspace(tmp_path),
        source_materialization=None,
    )

    assert (
        "create a new test file at a path absent from the current workspace" in prompt
    )
    assert "existing test that is not an acceptance test" not in prompt
    assert "Task requires a new test file" in guidance
    assert "path must not already exist" in guidance


def test_general_planning_prompt_keeps_existing_file_option():
    prompt = render_required_test_work(GENERAL_TEST_TASK)

    assert "existing editable test or a new test path" in prompt


def test_documentation_and_mixed_tasks_do_not_infer_test_writing():
    for task in (DOC_ONLY_TASK, MIXED_SOURCE_DOC_TASK):
        requirement = explicit_test_writing_requirement(task)
        assert requirement.required is False


def test_explicit_new_test_file_requirement_rejects_existing_test_write(tmp_path):
    root = _workspace(tmp_path)

    verdict = _validate(
        root, _plan("tests/test_invoice_acceptance.py", operation="write_file")
    )

    assert verdict.status != "accepted", verdict.reasons


def test_hard_wrapped_requirement_reads_as_one_sentence():
    wrapped = "Fix the parser. Add a\nregression test for this behavior."
    assert explicit_test_writing_requirement(wrapped).required is True
    # A list item or heading still starts its own statement.
    listed = "Do not add tests:\n- fix the parser\nRun the suite."
    assert explicit_test_writing_requirement(listed).required is False
