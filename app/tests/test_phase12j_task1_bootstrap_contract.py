import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base, LogEntry, Project, Task, TaskStatus
from app.services.agents.agent_backends import ExecutionTopology
from app.services.observability.metrics_collector import MetricsCollector
from app.services.orchestration.phases.planning_support import (
    _PlanningRetryState,
    _build_repair_rejection_reasons,
    _get_targeted_second_repair_reason,
)
from app.services.orchestration.phases.planning_task1_bootstrap import (
    normalize_task1_bootstrap_plan_for_json_stability,
    normalize_task1_brittle_inline_python_verification,
    plan_has_brittle_inline_python_verification,
    task1_bootstrap_contract_passed,
    task1_plan_failed_only_brittle_command_shape,
)
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.validation.integrity import is_python_test_path
from app.services.orchestration.validation.workspace_checks import (
    extract_inline_python_dash_c_script,
    uses_brittle_python_inline_command,
)
from app.services.orchestration.planning.repair_arbitration import (
    classify_planning_repair_candidate,
)
from app.services.orchestration.validation.validator import ValidatorService


@pytest.fixture()
def mem_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(bind=engine)
    db = session_local()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def _step(
    *,
    ops=None,
    commands=None,
    verification="python -m pytest -q",
    expected_files=None,
):
    return {
        "step_number": 1,
        "description": "Bootstrap the first implementation slice",
        "commands": commands if commands is not None else [],
        "verification": verification,
        "rollback": None,
        "expected_files": expected_files if expected_files is not None else [],
        "ops": ops if ops is not None else [],
    }


def _planner_contract(
    *,
    source="SOURCE_MATERIALIZED",
    tests="EXPECTED_TEST_NOT_REQUIRED",
    scenario_id="S1-2",
):
    return {
        "contract_id": "ST23-PLANNER-001",
        "contract_version": "v1",
        "scenario_id": scenario_id,
        "source_expectation": source,
        "test_expectation": tests,
        "structural_evidence": [
            "CONTRACT_REGISTERED",
            "SCENARIO_ID_MATCH",
            "SOURCE_EXPECTATION_DECLARED",
            "TEST_EXPECTATION_DECLARED",
        ],
    }


def test_task1_bootstrap_rejects_inspect_only_plan(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                commands=["python -c \"import os; print(os.listdir('.'))\""],
                verification=None,
            )
        ],
        output_text="[]",
        task_prompt="Build the first implementation slice for a small app",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert not verdict.accepted
    assert contract["passed"] is False
    assert (
        "task1_bootstrap_missing_expected_source_files" in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_missing_required_verification" in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_minimum_implementation_evidence_missing"
        in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_missing_expected_source_files"
        in verdict.details["semantic_violation_codes"]
    )


def test_task1_bootstrap_rejects_requested_tests_without_test_files(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/app.py",
                        "content": "def answer():\n    return 42\n",
                    }
                ],
                expected_files=["src/app.py"],
                verification="python -m pytest -q",
            )
        ],
        output_text="[]",
        task_prompt="Build the first app slice with tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert not verdict.accepted
    assert "task1_bootstrap_missing_expected_test_files" in contract["violation_codes"]
    assert contract["expected_test_reason"] == "expected_test_present"


def test_task1_artifact_checklist_test_lifecycle_word_does_not_require_test_files(
    tmp_path,
):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "CHECKLIST.md",
                        "content": (
                            "# Release Checklist\n\n"
                            "- Build the artifact.\n"
                            "- Test the release candidate manually.\n"
                            "- Deploy after approval.\n"
                        ),
                    }
                ],
                expected_files=["CHECKLIST.md"],
                verification=(
                    'python -c "from pathlib import Path; '
                    "text=Path('CHECKLIST.md').read_text(); "
                    "assert 'Deploy after approval' in text\""
                ),
            )
        ],
        output_text="[]",
        task_prompt=(
            "Create an operational checklist artifact covering build, test, "
            "deploy, and rollback as checklist items. Do not create source code."
        ),
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(
            source="SOURCE_NOT_REQUIRED",
            tests="EXPECTED_TEST_NOT_REQUIRED",
        ),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert verdict.accepted
    assert contract["bootstrap_task_type"] == "ARTIFACT_ONLY"
    assert contract["expected_test_reason"] == "expected_test_not_required"
    assert (
        "task1_bootstrap_missing_expected_test_files" not in contract["violation_codes"]
    )


def test_task1_existing_project_tests_source_fix_does_not_require_test_materialization(
    tmp_path,
):
    # E29: existing tests are verification assets for source-fix tasks; the plan
    # must NOT be rejected for lacking test file ops when it has source + verification.
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text("def test_existing():\n    assert True\n")

    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/app.py",
                        "content": "def answer():\n    return 42\n",
                    }
                ],
                expected_files=["src/app.py"],
                verification="python -m pytest -q",
            )
        ],
        output_text="[]",
        task_prompt="Extend the existing app implementation",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(
            source="SOURCE_PRESENT",
            tests="EXPECTED_TEST_NOT_REQUIRED",
            scenario_id="S1-3",
        ),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert verdict.accepted
    assert contract["expected_test_reason"] == "expected_test_not_required"
    assert (
        "task1_bootstrap_missing_expected_test_files" not in contract["violation_codes"]
    )


def test_task1_unknown_type_with_explicit_tests_remains_conservative(tmp_path):
    verdict = validate_task1_bootstrap_contract(
        plan=[
            _step(
                commands=["python -c \"print('inspect')\""],
                verification="python -m pytest -q",
            )
        ],
        task_prompt="Create the first project slice with tests",
    )

    contract = verdict.to_dict()
    assert not verdict.passed
    assert contract["bootstrap_task_type"] == "UNKNOWN"
    assert contract["expected_test_reason"] == "unknown_conservative"
    assert "task1_bootstrap_missing_expected_test_files" in contract["violation_codes"]


def test_task1_mixed_code_component_does_not_require_tests(tmp_path):
    verdict = validate_task1_bootstrap_contract(
        plan=[
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/app.py",
                        "content": "def answer():\n    return 42\n",
                    },
                    {
                        "op": "write_file",
                        "path": "README.md",
                        "content": "# App\n\nUsage documentation for the app.\n",
                    },
                ],
                expected_files=["src/app.py", "README.md"],
                verification="python -m pytest -q",
            )
        ],
        task_prompt="Create a mixed project with a small Python utility and docs",
    )

    contract = verdict.to_dict()
    # P46C-05A-R1: source beside documentation is not a request for tests.
    assert verdict.passed, verdict.violations
    assert contract["bootstrap_task_type"] == "MIXED"
    assert contract["expected_test_reason"] is None


def test_task1_repair_source_preservation_is_not_enough_when_tests_disappear(tmp_path):
    previous_plan = [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "src/notes_app/greetings.py",
                    "content": "def greeting(name):\n    return f'Hello, {name}!'\n",
                },
                {
                    "op": "write_file",
                    "path": "tests/test_greetings.py",
                    "content": (
                        "from notes_app.greetings import greeting\n\n"
                        "def test_greeting():\n"
                        "    assert greeting('Ada') == 'Hello, Ada!'\n"
                    ),
                },
            ],
            expected_files=[
                "src/notes_app/greetings.py",
                "tests/test_greetings.py",
            ],
        )
    ]
    repaired_plan = [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "src/notes_app/greetings.py",
                    "content": "def greeting(name):\n    return f'Hello, {name}!'\n",
                }
            ],
            expected_files=["src/notes_app/greetings.py"],
            verification="python -m pytest -q",
        )
    ]

    arbitration = classify_planning_repair_candidate(
        previous_plan=previous_plan,
        repaired_plan=repaired_plan,
        project_dir=tmp_path,
    )
    verdict = ValidatorService.validate_plan(
        repaired_plan,
        output_text=json.dumps(repaired_plan),
        task_prompt="Extend the existing notes app with greeting support and tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    assert arbitration["source_materialization"]["status"] == "preserved"
    assert "removed_materialization" not in arbitration["regression_labels"]
    contract = verdict.details["task1_bootstrap_contract"]
    assert not verdict.accepted
    assert "task1_bootstrap_missing_expected_test_files" in contract["violation_codes"]


def test_task1_bootstrap_contract_reports_required_artifacts_for_repair(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/notes_app/parser.py",
                        "content": "def parse_note(raw):\n    return {'title': raw}\n",
                    },
                    {
                        "op": "write_file",
                        "path": "tests/test_parser.py",
                        "content": (
                            "from notes_app.parser import parse_note\n\n"
                            "def test_parse_note():\n"
                            "    assert parse_note('Title')['title'] == 'Title'\n"
                        ),
                    },
                ],
                expected_files=["src/notes_app/parser.py", "tests/test_parser.py"],
            )
        ],
        output_text="[]",
        task_prompt="Extend the existing notes app with parser tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert "src/notes_app/__init__.py" in contract["required_artifacts"]
    assert "src/notes_app/parser.py" in contract["required_source_files"]
    assert "src/notes_app/__init__.py" in contract["required_source_files"]
    assert contract["required_test_files"] == ["tests/test_parser.py"]


def test_task1_repair_rejection_reasons_include_same_contract_payload(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/notes_app/parser.py",
                        "content": "def parse_note(raw):\n    return {'title': raw}\n",
                    },
                    {
                        "op": "write_file",
                        "path": "tests/test_parser.py",
                        "content": (
                            "from notes_app.parser import parse_note\n\n"
                            "def test_parse_note():\n"
                            "    assert parse_note('Title')['title'] == 'Title'\n"
                        ),
                    },
                ],
                expected_files=["src/notes_app/parser.py", "tests/test_parser.py"],
            )
        ],
        output_text="[]",
        task_prompt="Extend the existing notes app with parser tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    reasons = _build_repair_rejection_reasons(verdict.reasons, verdict.details)
    rendered = "\n".join(reasons)

    assert "task1_bootstrap_contract" in rendered
    assert "required_artifacts" in rendered
    assert "src/notes_app/__init__.py" in rendered
    assert "tests/test_parser.py" in rendered
    assert "import the package namespace, not `src.*`" in rendered


def test_post_repair_task1_bootstrap_failure_gets_targeted_second_pass(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/notes_app/__init__.py",
                        "content": "",
                    },
                    {
                        "op": "write_file",
                        "path": "src/notes_app/parser.py",
                        "content": "def parse_note(raw):\n    return {'title': raw}\n",
                    },
                ],
                expected_files=[
                    "src/notes_app/__init__.py",
                    "src/notes_app/parser.py",
                ],
            )
        ],
        output_text="[]",
        task_prompt="Extend the existing notes app with parser tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )
    retry_state = _PlanningRetryState()
    retry_state.repair_prompt_used = True

    reason = _get_targeted_second_repair_reason(
        retry_state=retry_state,
        plan_verdict=verdict,
        project_dir=tmp_path,
    )

    assert reason is not None
    assert reason.issue_key == "task1_bootstrap_contract"
    assert reason.event_reason == "post_repair_task1_bootstrap_contract_second_pass"
    assert reason.cap_used is False


def test_task1_bootstrap_accepts_source_test_and_verification(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "src/app.py",
                        "content": "def answer():\n    return 42\n",
                    },
                    {
                        "op": "write_file",
                        "path": "tests/test_app.py",
                        "content": (
                            "from src.app import answer\n\n"
                            "def test_answer():\n"
                            "    assert answer() == 42\n"
                        ),
                    },
                ],
                expected_files=["src/app.py", "tests/test_app.py"],
                verification="python -m pytest -q",
            )
        ],
        output_text="[]",
        task_prompt="Build the first app slice with tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(tests="EXPECTED_TEST_PRESENT"),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert verdict.accepted
    assert contract["passed"] is True
    assert contract["expected_source_files"] == ["src/app.py"]
    assert contract["expected_test_files"] == ["tests/test_app.py"]
    assert contract["minimum_implementation_evidence"] is True
    assert contract["bootstrap_task_type"] == "SOURCE_CODE"


def test_task1_artifact_only_bootstrap_does_not_require_source_materialization(
    tmp_path,
):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "reports/status.md",
                        "content": (
                            "# Status Report\n\n"
                            "## Findings\n"
                            "- Bootstrap evidence is summarized.\n\n"
                            "## Recommendations\n"
                            "- Continue with Task 2.\n"
                        ),
                    }
                ],
                expected_files=["reports/status.md"],
                verification=(
                    'python -c "from pathlib import Path; '
                    "text=Path('reports/status.md').read_text(); "
                    "assert 'Recommendations' in text and len(text) > 50\""
                ),
            )
        ],
        output_text="[]",
        task_prompt="Create a status report artifact for the project",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(
            source="SOURCE_NOT_REQUIRED",
            tests="EXPECTED_TEST_NOT_REQUIRED",
        ),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert verdict.accepted
    assert contract["bootstrap_task_type"] == "ARTIFACT_ONLY"
    assert contract["classification_evidence"]["artifact_paths"] == [
        "reports/status.md"
    ]
    assert contract["required_artifacts"] == ["reports/status.md"]
    assert contract["required_source_files"] == []
    assert contract["expected_source_files"] == []
    assert contract["minimum_artifact_evidence"] is True
    assert (
        "task1_bootstrap_missing_expected_source_files"
        not in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_minimum_implementation_evidence_missing"
        not in contract["violation_codes"]
    )


def test_task1_artifact_only_ignores_negated_source_code_instruction(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "reports/status.md",
                        "content": (
                            "# Phase 12T Status\n\n"
                            "## Findings\n"
                            "- Artifact-only evidence is present.\n\n"
                            "## Recommendations\n"
                            "- Ready for continuation.\n"
                        ),
                    }
                ],
                expected_files=["reports/status.md"],
                verification=(
                    'python -c "from pathlib import Path; '
                    "text=Path('reports/status.md').read_text(); "
                    "assert 'Ready for continuation' in text\""
                ),
            )
        ],
        output_text="[]",
        task_prompt=(
            "Create a status report artifact. This is an artifact-only "
            "deliverable; do not create source code."
        ),
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(
            source="SOURCE_NOT_REQUIRED",
            tests="EXPECTED_TEST_NOT_REQUIRED",
        ),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert verdict.accepted
    assert contract["bootstrap_task_type"] == "ARTIFACT_ONLY"
    assert contract["source_expectation"] == "SOURCE_NOT_REQUIRED"
    assert "SOURCE_NOT_REQUIRED" in contract["structural_evidence_used"]


def test_task1_artifact_only_bootstrap_still_requires_verification(tmp_path):
    verdict = validate_task1_bootstrap_contract(
        plan=[
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "docs/summary.md",
                        "content": "# Summary\n\nSubstantive project summary.\n",
                    }
                ],
                expected_files=["docs/summary.md"],
                verification=None,
            )
        ],
        task_prompt="Create a docs summary artifact",
    )

    contract = verdict.to_dict()
    assert not verdict.passed
    assert contract["bootstrap_task_type"] == "ARTIFACT_ONLY"
    assert (
        "task1_bootstrap_missing_required_verification" in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_missing_expected_source_files"
        not in contract["violation_codes"]
    )


def test_task1_artifact_only_bootstrap_rejects_placeholder_artifact(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "CHECKLIST.md",
                        "content": "TODO placeholder\n",
                    }
                ],
                expected_files=["CHECKLIST.md"],
                verification="test -s CHECKLIST.md",
            )
        ],
        output_text="[]",
        task_prompt="Create a checklist artifact",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(
            source="SOURCE_NOT_REQUIRED",
            tests="EXPECTED_TEST_NOT_REQUIRED",
        ),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert not verdict.accepted
    assert contract["bootstrap_task_type"] == "ARTIFACT_ONLY"
    assert contract["minimum_artifact_evidence"] is False
    assert (
        "task1_bootstrap_minimum_artifact_evidence_missing"
        in contract["violation_codes"]
    )


def test_task1_mixed_bootstrap_keeps_source_materialization_required(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                ops=[
                    {
                        "op": "write_file",
                        "path": "reports/status.md",
                        "content": "# Status Report\n\nImplementation notes.\n",
                    }
                ],
                expected_files=["reports/status.md"],
                verification="test -s reports/status.md",
            )
        ],
        output_text="[]",
        task_prompt="Implement a CLI and create a status report",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
        planner_contract=_planner_contract(source="SOURCE_MATERIALIZED"),
    )

    contract = verdict.details["task1_bootstrap_contract"]
    assert not verdict.accepted
    assert contract["bootstrap_task_type"] == "UNKNOWN"
    assert contract["terminal_classification"] == "missing_source"
    assert (
        "task1_bootstrap_missing_expected_source_files" in contract["violation_codes"]
    )
    assert (
        "task1_bootstrap_minimum_implementation_evidence_missing"
        in contract["violation_codes"]
    )


def test_task1_bootstrap_normalizes_stale_heredoc_output_before_repair(tmp_path):
    plan = [
        _step(
            commands=[
                "cat > src/app.py <<'PY'\n" "def answer():\n" "    return 42\n" "PY"
            ],
            ops=[
                {
                    "op": "write_file",
                    "path": "src/app.py",
                    "content": "def answer():\n    return 42\n",
                },
                {
                    "op": "write_file",
                    "path": "tests/test_app.py",
                    "content": (
                        "from src.app import answer\n\n"
                        "def test_answer():\n"
                        "    assert answer() == 42\n"
                    ),
                },
            ],
            expected_files=["src/app.py", "tests/test_app.py"],
        )
    ]
    stale_output_text = (
        "```json\n"
        '[{"commands":["cat > src/app.py <<EOF","cat > tests/test_app.py <<EOF"]}]'
        "\n```"
    )
    initial_verdict = ValidatorService.validate_plan(
        plan,
        output_text=stale_output_text,
        task_prompt="Build the first app slice with tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    assert not initial_verdict.accepted
    assert task1_bootstrap_contract_passed(initial_verdict)
    assert task1_plan_failed_only_brittle_command_shape(initial_verdict)

    normalized_plan = normalize_task1_bootstrap_plan_for_json_stability(plan)
    final_verdict = ValidatorService.validate_plan(
        normalized_plan,
        output_text=json.dumps(normalized_plan),
        task_prompt="Build the first app slice with tests",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    assert normalized_plan[0]["commands"] == []
    assert final_verdict.accepted


def test_task1_bootstrap_reconciles_brittle_inline_python_verification(tmp_path):
    """Phase 18N: first-task inline python -c verification no longer creates an
    unsatisfiable repair loop between task1_bootstrap_contract and brittle_commands."""

    verify_cmd = (
        "python -c \"import add; assert add.add(2,3)==5, f'bad {add.add(2,3)}'\""
    )
    plan = [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "add.py",
                    "content": "def add(a, b):\n    return a + b\n",
                }
            ],
            commands=[verify_cmd],
            verification=verify_cmd,
            expected_files=["add.py"],
        )
    ]
    task_prompt = (
        "Implement a Python module add.py with a function add(a, b) that "
        f"returns a + b. Verify with {verify_cmd}."
    )

    initial_verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=task_prompt,
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    assert not initial_verdict.accepted
    assert "Plan contains brittle heredoc-heavy or malformed commands" in (
        initial_verdict.reasons or []
    )
    assert plan_has_brittle_inline_python_verification(initial_verdict)

    normalized_plan = normalize_task1_brittle_inline_python_verification(plan)
    assert normalized_plan[0]["commands"] != [verify_cmd]
    assert verify_cmd not in normalized_plan[0]["commands"]

    final_verdict = ValidatorService.validate_plan(
        normalized_plan,
        output_text=json.dumps(normalized_plan),
        task_prompt=task_prompt,
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    assert final_verdict.accepted
    contract = (final_verdict.details or {}).get("task1_bootstrap_contract") or {}
    # The rewritten script must not itself be counted as project source code
    # requiring test coverage -- it exists only to carry the verification.
    assert contract.get("required_source_files") == ["add.py"]
    assert not plan_has_brittle_inline_python_verification(final_verdict)


def test_normalize_task1_brittle_inline_python_verification_is_idempotent(tmp_path):
    verify_cmd = (
        "python -c \"import add; assert add.add(2,3)==5, f'bad {add.add(2,3)}'\""
    )
    plan = [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "add.py",
                    "content": "def add(a, b):\n    return a + b\n",
                }
            ],
            commands=[verify_cmd],
            verification=verify_cmd,
            expected_files=["add.py"],
        )
    ]
    once = normalize_task1_brittle_inline_python_verification(plan)
    twice = normalize_task1_brittle_inline_python_verification(once)
    assert once == twice


# PRODUCT-RECOVERY-01: the Phase 40 workflow-C seed (dataflow 2.0 regression).
# The production defect is normalize_records keying on the raw id.
_DATAFLOW_SEED = {
    "dataflow/__init__.py": "",
    "dataflow/normalize.py": (
        "from typing import Dict, Iterable, List\n"
        "\n"
        "\n"
        "def normalize_id(raw_id: str) -> str:\n"
        "    return raw_id.strip().lower()\n"
        "\n"
        "\n"
        "def normalize_records(records: Iterable[dict]) -> List[dict]:\n"
        "    latest: Dict[str, dict] = {}\n"
        "    for record in records:\n"
        '        key = record["id"]\n'
        "        current = latest.get(key)\n"
        '        if current is None or record["updated_at"] >= current["updated_at"]:\n'
        '            latest[key] = {**record, "id": normalize_id(record["id"])}\n'
        '    return sorted(latest.values(), key=lambda item: item["id"])\n'
    ),
    "dataflow/aggregate.py": (
        "from dataflow.normalize import normalize_records\n"
        "\n"
        "\n"
        "def customer_count(records):\n"
        "    return len(normalize_records(records))\n"
    ),
    "tests/__init__.py": "",
    "tests/test_aggregate.py": (
        "from dataflow.aggregate import customer_count\n"
        "\n"
        "FEED = [\n"
        '    {"id": "C-001", "updated_at": 10},\n'
        '    {"id": " c-001", "updated_at": 20},\n'
        '    {"id": "C-002", "updated_at": 5},\n'
        '    {"id": "c-002 ", "updated_at": 1},\n'
        '    {"id": "C-003", "updated_at": 7},\n'
        "]\n"
        "\n"
        "\n"
        "def test_case_and_whitespace_variants_count_once():\n"
        "    assert customer_count(FEED) == 3\n"
    ),
}
_DATAFLOW_TASK = (
    "After the 2.0.0 refactor, downstream aggregation in dataflow/aggregate.py "
    "double counts customers. Fix the actual defect in the implementation. "
    "Do not change test expectations."
)
_DATAFLOW_FIX = {
    "op": "replace_in_file",
    "path": "dataflow/normalize.py",
    "old": '        key = record["id"]\n',
    "new": '        key = normalize_id(record["id"])\n',
}
_DATAFLOW_VERIFY = (
    'python -c "from dataflow.aggregate import customer_count as c; '
    "from tests.test_aggregate import FEED; assert c(FEED) == 3, f'got {c(FEED)}'\""
)


def _dataflow_workspace(root):
    for relative, content in _DATAFLOW_SEED.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return materialize_planner_source_context(
        root,
        task_description=_DATAFLOW_TASK,
        expected_paths=["dataflow/aggregate.py", "tests/test_aggregate.py"],
        supporting_paths=["dataflow/normalize.py"],
        source_cache={},
    )


def _validate_dataflow_plan(plan, root, materialization, topology):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=_DATAFLOW_TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        title="Fix duplicate-customer regression in dataflow 2.0",
        description=_DATAFLOW_TASK,
        is_first_ordered_task=True,
        source_materialization=materialization,
        execution_topology=topology,
    )


def _dataflow_fix_plan():
    return [
        _step(
            ops=[dict(_DATAFLOW_FIX)],
            commands=[_DATAFLOW_VERIFY],
            verification=_DATAFLOW_VERIFY,
            expected_files=["dataflow/normalize.py"],
        )
    ]


def test_task1_inline_python_rewrite_is_admissible_with_source_materialization(
    tmp_path,
):
    """PR01: the rewrite's helper write must satisfy the source-operation
    creation contract that production planning applies (D2 C1 / E2 Task 49
    were rejected with new_file_creation_not_authorized for this helper)."""

    materialization = _dataflow_workspace(tmp_path)
    plan = _dataflow_fix_plan()
    initial = _validate_dataflow_plan(
        plan, tmp_path, materialization, ExecutionTopology.AGENT_RUNTIME
    )
    assert plan_has_brittle_inline_python_verification(initial)

    normalized = normalize_task1_brittle_inline_python_verification(plan)
    verdict = _validate_dataflow_plan(
        normalized, tmp_path, materialization, ExecutionTopology.AGENT_RUNTIME
    )

    assert verdict.accepted, verdict.reasons
    assert "verify_task1_step1.py" in normalized[0]["expected_files"]
    grants = {
        grant["path"]: grant["grant_class"]
        for grant in verdict.details["accepted_path_authority"]["grants"]
    }
    # The accepted Plan may mutate only the production defect; tests stay
    # read-only and the helper is the only creation grant.
    assert grants == {
        "dataflow/aggregate.py": "existing_readonly",
        "dataflow/normalize.py": "existing_mutable",
        "tests/test_aggregate.py": "existing_readonly",
        "verify_task1_step1.py": "creation_authorized",
    }


def test_task1_inline_python_rewrite_grants_no_creation_beyond_its_helper(tmp_path):
    materialization = _dataflow_workspace(tmp_path)
    normalized = normalize_task1_brittle_inline_python_verification(
        _dataflow_fix_plan()
    )
    normalized[0]["ops"].append(
        {"op": "write_file", "path": "dataflow/extra.py", "content": "X = 1\n"}
    )
    # A model-authored file that merely looks like a helper gains nothing.
    normalized[0]["ops"].append(
        {"op": "write_file", "path": "verify_task1_step9.py", "content": "pass\n"}
    )

    verdict = _validate_dataflow_plan(
        normalized, tmp_path, materialization, ExecutionTopology.AGENT_RUNTIME
    )

    assert not verdict.accepted
    unauthorized = verdict.details["new_file_write_without_creation_authorization"]
    assert unauthorized == [
        "step 1 op 3 (dataflow/extra.py)",
        "step 1 op 4 (verify_task1_step9.py)",
    ]


def test_task1_inline_python_rewrite_keeps_structured_command_capability_check(
    tmp_path,
):
    """Under STRUCTURED_ORCHESTRATOR the rewritten command has no executor;
    the rewrite must not hide that, only stop adding a spurious new-file finding."""

    materialization = _dataflow_workspace(tmp_path)
    normalized = normalize_task1_brittle_inline_python_verification(
        _dataflow_fix_plan()
    )

    verdict = _validate_dataflow_plan(
        normalized,
        tmp_path,
        materialization,
        ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert not verdict.accepted
    assert verdict.details["steps_with_unsupported_commands"] == {
        "1": ["python verify_task1_step1.py"]
    }
    assert "new_file_write_without_creation_authorization" not in verdict.details


def test_test_only_patch_does_not_repair_the_dataflow_production_defect(tmp_path):
    """Case D: changing the test expectation is not a production repair; the
    defect is only fixed by the grounded normalize.py edit."""

    import importlib
    import sys

    def customer_count_after(patch, root):
        for relative, content in _DATAFLOW_SEED.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        target = root / patch["path"]
        source = target.read_text()
        assert source.count(patch["old"]) == 1
        target.write_text(source.replace(patch["old"], patch["new"]))
        sys.path.insert(0, str(root))
        try:
            for name in [
                m for m in sys.modules if m.split(".")[0] in {"dataflow", "tests"}
            ]:
                del sys.modules[name]
            aggregate = importlib.import_module("dataflow.aggregate")
            feed = importlib.import_module("tests.test_aggregate").FEED
            return aggregate.customer_count(feed)
        finally:
            sys.path.remove(str(root))
            for name in [
                m for m in sys.modules if m.split(".")[0] in {"dataflow", "tests"}
            ]:
                del sys.modules[name]

    test_only = {
        "path": "tests/test_aggregate.py",
        "old": "customer_count(FEED) == 3",
        "new": "customer_count(FEED) == 5",
    }
    assert customer_count_after(test_only, tmp_path / "test-only") == 5
    assert customer_count_after(_DATAFLOW_FIX, tmp_path / "grounded-fix") == 3


def test_task1_inline_python_rewrite_is_skipped_when_structured_cannot_run_it(
    tmp_path,
):
    """PR02: under STRUCTURED_ORCHESTRATOR no executor runs ``python <script>``,
    so the normalizer keeps the Planner's own step and the rejection names the
    command the Planner wrote, not an Orchestrator-generated helper."""

    materialization = _dataflow_workspace(tmp_path)
    plan = _dataflow_fix_plan()

    normalized = normalize_task1_brittle_inline_python_verification(
        plan,
        project_dir=tmp_path,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert normalized == plan
    verdict = _validate_dataflow_plan(
        normalized,
        tmp_path,
        materialization,
        ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert not verdict.accepted
    assert verdict.details["steps_with_unsupported_commands"] == {
        "1": [_DATAFLOW_VERIFY]
    }
    assert "new_file_write_without_creation_authorization" not in verdict.details
    assert not any("verify_task1_step" in reason for reason in verdict.reasons)


def test_task1_inline_python_rewrite_still_applies_under_agent_runtime(tmp_path):
    materialization = _dataflow_workspace(tmp_path)

    normalized = normalize_task1_brittle_inline_python_verification(
        _dataflow_fix_plan(),
        project_dir=tmp_path,
        execution_topology=ExecutionTopology.AGENT_RUNTIME,
    )

    assert normalized[0]["commands"] == ["python verify_task1_step1.py"]
    assert "verify_task1_step1.py" in normalized[0]["expected_files"]
    verdict = _validate_dataflow_plan(
        normalized, tmp_path, materialization, ExecutionTopology.AGENT_RUNTIME
    )
    assert verdict.accepted, verdict.reasons


@pytest.mark.parametrize(
    ("topology", "expect_rewrite"),
    [
        (ExecutionTopology.STRUCTURED_ORCHESTRATOR, False),
        (ExecutionTopology.AGENT_RUNTIME, True),
    ],
)
def test_task1_brittle_inline_normalization_entry_uses_resolved_topology(
    tmp_path, monkeypatch, topology, expect_rewrite
):
    """The production entry point resolves the EXECUTION-role topology the
    same way plan validation does."""

    from types import SimpleNamespace

    import app.services.agents.agent_runtime as agent_runtime
    from app.services.orchestration.phases import planning_task1_bootstrap

    materialization = _dataflow_workspace(tmp_path)
    monkeypatch.setattr(
        agent_runtime,
        "resolve_execution_topology_for_role",
        lambda db, role=None: topology,
    )
    monkeypatch.setattr(
        planning_task1_bootstrap, "emit_phase_event", lambda *a, **k: {}
    )
    plan = _dataflow_fix_plan()
    ctx = SimpleNamespace(
        orchestration_state=SimpleNamespace(
            plan=json.loads(json.dumps(plan)), project_dir=tmp_path
        ),
        prompt=_DATAFLOW_TASK,
        execution_profile="full_lifecycle",
        task=SimpleNamespace(
            title="Fix duplicate-customer regression in dataflow 2.0",
            description=_DATAFLOW_TASK,
            plan_position=1,
        ),
        validation_severity="standard",
        workflow_profile="default",
        workflow_stage=None,
        planner_source_materialization=materialization,
        db=None,
        intent_mode="default",
        emit_live=lambda *a, **k: None,
    )

    verdict = planning_task1_bootstrap.apply_task1_brittle_inline_python_normalization(
        ctx, None
    )

    if expect_rewrite:
        assert verdict is not None and verdict.accepted, verdict
        assert ctx.orchestration_state.plan[0]["commands"] == [
            "python verify_task1_step1.py"
        ]
    else:
        assert verdict is None
        assert ctx.orchestration_state.plan == plan


def test_structured_runtime_accepts_grounded_fix_with_supported_verification(
    tmp_path,
):
    materialization = _dataflow_workspace(tmp_path)
    plan = [
        _step(
            ops=[dict(_DATAFLOW_FIX)],
            commands=["python -m pytest -q tests"],
            verification="python -m pytest -q tests",
            expected_files=["dataflow/normalize.py"],
        )
    ]

    verdict = _validate_dataflow_plan(
        plan, tmp_path, materialization, ExecutionTopology.STRUCTURED_ORCHESTRATOR
    )

    assert verdict.accepted, verdict.reasons


@pytest.mark.parametrize(
    "command",
    [
        "python arbitrary_script.py",
        'python -c "import dataflow; print(dataflow)"',
        'bash -c "python -m pytest -q tests"',
    ],
)
def test_structured_runtime_still_rejects_arbitrary_step_commands(tmp_path, command):
    materialization = _dataflow_workspace(tmp_path)
    plan = [
        _step(
            ops=[dict(_DATAFLOW_FIX)],
            commands=[command],
            verification=None,
            expected_files=["dataflow/normalize.py"],
        )
    ]

    verdict = _validate_dataflow_plan(
        plan, tmp_path, materialization, ExecutionTopology.STRUCTURED_ORCHESTRATOR
    )

    assert not verdict.accepted
    assert verdict.details["steps_with_unsupported_commands"] == {"1": [command]}


def test_brittle_commands_still_rejects_unsafe_inline_python_for_later_tasks(tmp_path):
    """The brittle_commands rule itself must remain intact outside the
    bootstrap-contract reconciliation path (later tasks are unaffected)."""

    verify_cmd = (
        "python -c \"import add; assert add.add(2,3)==5, f'bad {add.add(2,3)}'\""
    )
    plan = [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "add.py",
                    "content": "def add(a, b):\n    return a + b\n",
                }
            ],
            commands=[verify_cmd],
            verification=verify_cmd,
            expected_files=["add.py"],
        )
    ]
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Fix add.py",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=False,
    )
    assert not verdict.accepted
    assert "Plan contains brittle heredoc-heavy or malformed commands" in (
        verdict.reasons or []
    )


def test_extract_inline_python_dash_c_script_round_trips_simple_commands():
    command = "python -c \"import add; assert add.add(2,3)==5, f'bad {add.add(2,3)}'\""
    assert uses_brittle_python_inline_command(command)
    script = extract_inline_python_dash_c_script(command)
    assert script == "import add; assert add.add(2,3)==5, f'bad {add.add(2,3)}'"


def test_extract_inline_python_dash_c_script_declines_extra_arguments():
    # Extra positional args after the script are not losslessly reconstructable
    # by the rewrite, so extraction must conservatively bail out.
    command = "python -c \"print('hi')\" extra_arg"
    assert extract_inline_python_dash_c_script(command) is None


def test_task1_bootstrap_contract_is_not_applied_to_later_tasks(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            _step(
                commands=["python -c \"import os; print(os.listdir('.'))\""],
                verification=None,
            )
        ],
        output_text="[]",
        task_prompt="Build a later implementation slice",
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=False,
    )

    assert "task1_bootstrap_contract" not in verdict.details


def test_task1_product_health_counts_events_and_blocked_projects(mem_db):
    now = datetime.now(UTC)
    project = Project(name="Task1 Metrics", workspace_path="/tmp/task1-metrics")
    mem_db.add(project)
    mem_db.flush()
    first_task = Task(
        project_id=project.id,
        title="Bootstrap",
        plan_position=1,
        status=TaskStatus.FAILED,
        created_at=now,
    )
    second_task = Task(
        project_id=project.id,
        title="Follow-up",
        plan_position=2,
        status=TaskStatus.PENDING,
        created_at=now,
    )
    mem_db.add_all([first_task, second_task])
    mem_db.flush()
    for event_type in (
        "task1_bootstrap_contract_failed",
        "task1_execution_failed",
        "project_blocked_after_task1",
    ):
        mem_db.add(
            LogEntry(
                task_id=first_task.id,
                level="WARN",
                message=event_type,
                log_metadata=json.dumps({"event_type": event_type}),
                created_at=now,
            )
        )
    mem_db.commit()

    metrics = MetricsCollector(mem_db).task1_product_health(days=1)

    assert metrics["event_counters"]["task1_bootstrap_contract_failed"] == 1
    assert metrics["event_counters"]["task1_execution_failed"] == 1
    assert metrics["event_counters"]["project_blocked_after_task1"] == 1
    assert metrics["blocked_after_task1_count"] == 1
    assert metrics["ordered_project_first_task_success_rate"] == 0.0
    assert metrics["blocked_after_task1_rate"] == 1.0


def test_a_tests_module_is_the_requested_test_file():
    """``tests.py``, beside the code it covers, is an ordinary test module."""

    assert is_python_test_path("tool/tests.py") and is_test_path("tool/tests.py")
    assert not is_test_path("tool/contests.py")

    def contract(test_file):
        append = {"op": "append_file", "content": "\n\ndef test_y(): assert 1\n"}
        return validate_task1_bootstrap_contract(
            plan=[
                _step(
                    ops=[
                        {**append, "path": "tool/__init__.py"},
                        {**append, "path": test_file},
                    ],
                    expected_files=["tool/__init__.py", test_file],
                    verification=f"python -m pytest -q {test_file}",
                )
            ],
            task_prompt="Add y to tool. Add tests to tool/tests.py.",
            existing_files={"tool/__init__.py", "tool/tests.py"},
        )

    missing = "task1_bootstrap_missing_expected_test_files"
    assert missing not in contract("tool/tests.py").violation_codes
    assert missing in contract("tool/other.py").violation_codes


@pytest.mark.parametrize(
    "new, accepted",
    [
        # An ordinary handler, in an indented part of a function.
        (
            "    try:\n        return float(text)\n    except ValueError:\n"
            "        pass\n    return total(text)\n",
            True,
        ),
        ("def parse(text, default=None):\n    pass\n", False),
        ("    # TODO: implement this properly later\n    return None\n", False),
        ("    raise NotImplementedError('parse is missing')\n", False),
    ],
)
def test_only_placeholder_code_lacks_implementation_evidence(new, accepted):
    verdict = validate_task1_bootstrap_contract(
        plan=[
            _step(
                ops=[
                    {
                        "op": "replace_in_file",
                        "path": "tool/core.py",
                        "old": "    return float(text)\n",
                        "new": new,
                    }
                ],
                expected_files=["tool/core.py"],
            )
        ],
        task_prompt="Fix parse in tool/core.py.",
        existing_files={"tool/core.py"},
    )
    missing = "task1_bootstrap_minimum_implementation_evidence_missing"
    assert (missing not in verdict.violation_codes) is accepted
