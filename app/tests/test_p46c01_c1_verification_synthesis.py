"""Contained Planning does not invent verification the Gateway refuses."""

from datetime import datetime, timezone
import json

import pytest

from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.phases.planning_verification import (
    _strengthen_weak_expected_file_verifications,
)
from app.services.orchestration.execution.execution_flow import assess_step_execution
from app.services.orchestration.phases.planning_plan_shape import (
    split_repaired_single_step_full_lifecycle_plan,
)
from app.services.orchestration.validation.rules.core_execution_capability import (
    c2_sandbox_route_admits_verification,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.execution.executor import ExecutorService
from app.tests.test_p43_product25a_r1_c2_verification_admission import STRUCTURED
from app.tests.phase33c4_test_helpers import executor_test_authority


def test_structured_expected_file_keeps_absent_verification_in_normal_contained_mode(
    monkeypatch,
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    plan = [
        {
            "description": "Edit pollcount tally",
            "commands": [],
            "ops": [
                {"op": "write_file", "path": "pollcount/tally.py", "content": "x=1\n"}
            ],
            "expected_files": ["pollcount/tally.py"],
            "verification": None,
        }
    ]
    result = _strengthen_weak_expected_file_verifications(
        sanitize_common_plan_issues(plan)
    )
    assert result[0]["verification"] is None
    assert result[0]["expected_files"] == ["pollcount/tally.py"]


@pytest.mark.parametrize("present", [True, False])
def test_execution_consumer_checks_expected_file_without_verification(
    tmp_path, monkeypatch, present
):
    from app.services.orchestration.validation.validator import ValidatorService

    if present:
        (tmp_path / "target.py").write_text("value = 1\n")
    monkeypatch.setattr(
        ValidatorService,
        "validate_step_success",
        lambda **kw: type("V", (), {"accepted": True})(),
    )
    result = assess_step_execution(
        db=None,
        session_id=1,
        task_id=1,
        project_dir=tmp_path,
        step={
            "ops": [
                {"op": "write_file", "path": "target.py", "content": "value = 1\n"}
            ],
            "commands": [],
            "expected_files": ["target.py"],
            "verification": None,
        },
        step_result={"status": "success"},
        step_started_at=datetime.now(timezone.utc),
        validation_profile="default",
    )
    assert result.step_status == ("success" if present else "failed")
    assert result.missing_files == ([] if present else ["target.py"])


def test_split_keeps_explicit_pytest_and_avoids_inline_existence(monkeypatch, tmp_path):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    (tmp_path / "tests").mkdir()
    split = split_repaired_single_step_full_lifecycle_plan(
        [
            {
                "description": "Implement and test",
                "ops": [{"op": "write_file", "path": "target.py", "content": "x=1"}],
                "expected_files": ["target.py"],
                "verification": "python -m pytest tests -q",
            }
        ]
    )
    # P46D-05: no inspection step on the contained route.
    implement, verify = split
    assert implement["verification"] is None
    assert verify["verification"] == "python -m pytest tests -q"
    assert c2_sandbox_route_admits_verification(verify["verification"], tmp_path)


def test_faithful_synthetic_whole_plan_passes_contained_validator(
    monkeypatch, tmp_path
):
    """FAITHFUL_SYNTHETIC_WHOLE_PLAN_REPRODUCTION, not the TE 411 response."""
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    (tmp_path / "pollcount").mkdir()
    (tmp_path / "pollcount" / "tally.py").write_text("def tally():\n    return 0\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_tally.py").write_text(
        "def test_initial():\n    assert True\n"
    )
    raw = [
        {
            "description": "Fix pollcount transfer counting",
            "commands": [],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "pollcount/tally.py",
                    "old": "return 0",
                    "new": "return 1",
                }
            ],
            "expected_files": ["pollcount/tally.py"],
            "verification": None,
        },
        {
            "description": "Add regression tests",
            "commands": [],
            "ops": [
                {
                    "op": "append_file",
                    "path": "tests/test_tally.py",
                    "content": "\n\ndef test_transfer():\n    assert True\n",
                }
            ],
            "expected_files": ["tests/test_tally.py"],
            "verification": None,
        },
        {
            "description": "Run regression tests",
            "commands": ["python -m pytest tests -q"],
            "expected_files": [],
            "verification": "python -m pytest tests -q",
        },
    ]
    plan = _strengthen_weak_expected_file_verifications(
        sanitize_common_plan_issues(raw)
    )
    assert plan[0]["verification"] is None
    assert plan[0]["expected_files"] == ["pollcount/tally.py"]
    assert plan[0]["ops"][0]["old"] == "return 0"
    assert plan[0]["ops"][0]["new"] == "return 1"
    assert plan[1]["ops"][0]["op"] == "append_file"
    assert plan[2]["verification"] == "python -m pytest tests -q"
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(raw),
        task_prompt="Fix pollcount transfer counting. Add regression tests and run pytest.",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="Fix pollcount transfer counting",
        description="Add regression tests and run pytest.",
        execution_topology=STRUCTURED,
    )
    assert verdict.status == "accepted", (verdict.status, verdict.reasons)
    without_pytest = ValidatorService.validate_plan(
        plan[:2],
        output_text=json.dumps(raw[:2]),
        task_prompt="Fix pollcount transfer counting. Add regression tests and run pytest.",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="Fix pollcount transfer counting",
        description="Add regression tests and run pytest.",
        execution_topology=STRUCTURED,
    )
    assert without_pytest.status != "accepted"
    unsupported = [dict(step) for step in plan]
    unsupported[2]["verification"] = 'python -c "import pathlib; print(1)"'
    unsupported[2]["commands"] = [unsupported[2]["verification"]]
    refused = ValidatorService.validate_plan(
        unsupported,
        output_text=json.dumps(unsupported),
        task_prompt="Fix pollcount transfer counting. Add regression tests and run pytest.",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="Fix pollcount transfer counting",
        description="Add regression tests and run pytest.",
        execution_topology=STRUCTURED,
    )
    assert refused.status != "accepted"
    assert any(
        "unsupported_verification_command" in reason for reason in refused.reasons
    )


def test_exact_structured_write_does_not_invent_inline_content_check(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    plan = sanitize_common_plan_issues(
        [
            {
                "description": "Write exact source",
                "commands": [],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "source.py",
                        "content": "answer = 42\n",
                    }
                ],
                "expected_files": ["source.py"],
                "verification": None,
            }
        ]
    )
    assert _strengthen_weak_expected_file_verifications(plan)[0]["verification"] is None


def test_distinct_exact_writes_do_not_invent_inline_content_check(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    plan = sanitize_common_plan_issues(
        [
            {
                "description": "Write source and tests",
                "commands": [],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "source.py",
                        "content": "answer = 42\n",
                    },
                    {
                        "op": "write_file",
                        "path": "tests/test_source.py",
                        "content": "def test_answer():\n    assert True\n",
                    },
                ],
                "expected_files": ["source.py", "tests/test_source.py"],
                "verification": None,
            }
        ]
    )
    assert _strengthen_weak_expected_file_verifications(plan)[0]["verification"] is None


def test_write_then_append_preserves_written_content_without_inline_check(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    plan = sanitize_common_plan_issues(
        [
            {
                "description": "Write then append",
                "commands": [],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "source.py",
                        "content": "answer = 42\n",
                    },
                    {"op": "append_file", "path": "source.py", "content": "more = 3\n"},
                ],
                "expected_files": ["source.py"],
                "verification": None,
            }
        ]
    )
    assert _strengthen_weak_expected_file_verifications(plan)[0]["verification"] is None


@pytest.mark.parametrize(
    "next_op",
    [
        {
            "op": "replace_in_file",
            "path": "source.py",
            "old": "answer = 41",
            "new": "answer = 42",
        },
        {"op": "write_file", "path": "source.py", "content": "answer = 42\n"},
    ],
)
def test_intermediate_write_needle_is_not_a_final_verification_obligation(
    monkeypatch, tmp_path, next_op
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    (tmp_path / "source.py").write_text("original = 0\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_source.py").write_text(
        "def test_ok():\n    assert True\n"
    )
    ops = [
        {"op": "write_file", "path": "source.py", "content": "answer = 41\n"},
        next_op,
    ]
    raw = [
        {
            "description": "Write then correct source",
            "commands": [],
            "ops": ops,
            "expected_files": ["source.py"],
            "verification": None,
        },
        {
            "description": "Run regression tests",
            "commands": ["python -m pytest tests -q"],
            "verification": "python -m pytest tests -q",
            "expected_files": [],
        },
    ]
    plan = _strengthen_weak_expected_file_verifications(
        sanitize_common_plan_issues(raw)
    )
    assert "answer = 41" not in str(plan[0]["verification"] or "")
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    monkeypatch.delenv("C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", raising=False)
    outcome = ExecutorService.execute_file_ops(
        tmp_path, ops, accepted_path_authority=executor_test_authority(tmp_path, ops)
    )
    assert outcome["success"] is True, outcome
    assert (tmp_path / "source.py").read_text() == "answer = 42\n"
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(raw),
        task_prompt="Fix source and run regression tests.",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="Fix source",
        description="Run regression tests.",
        execution_topology=STRUCTURED,
    )
    assert verdict.status == "accepted", (verdict.status, verdict.reasons)


def test_explicit_expected_content_is_retained_and_refused_when_route_cannot_run_it(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    (tmp_path / "source.py").write_text("answer = 42\n")
    plan = sanitize_common_plan_issues(
        [
            {
                "op": "check",
                "path": "source.py",
                "expected_content": "answer = 42",
                "description": "Check requested content",
                "commands": [],
                "expected_files": ["source.py"],
                "verification": None,
            }
        ]
    )
    assert "answer = 42" in plan[0]["verification"]
    assert not c2_sandbox_route_admits_verification(plan[0]["verification"], tmp_path)
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Check requested content",
        execution_profile="implementation",
        project_dir=tmp_path,
        execution_topology=STRUCTURED,
    )
    assert verdict.status != "accepted"
    assert any(
        "unsupported_verification_command" in reason for reason in verdict.reasons
    )


def test_failed_structured_replace_remains_failed(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    (tmp_path / "source.py").write_text("answer = 42\n")
    ops = [
        {
            "op": "replace_in_file",
            "path": "source.py",
            "old": "missing anchor",
            "new": "replacement",
        }
    ]
    outcome = ExecutorService.execute_file_ops(
        tmp_path, ops, accepted_path_authority=executor_test_authority(tmp_path, ops)
    )
    assert outcome["success"] is False
    assert (tmp_path / "source.py").read_text() == "answer = 42\n"


@pytest.mark.parametrize(
    "verification, accepted",
    [
        ("python -m pytest tests -q", True),
        (
            'python -c "import pathlib; print(pathlib.Path("source.py").exists())"',
            False,
        ),
    ],
)
def test_explicit_verification_is_preserved_and_route_checked(
    monkeypatch, tmp_path, verification, accepted
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    (tmp_path / "tests").mkdir()
    step = {
        "description": "Run tests",
        "commands": [verification],
        "verification": verification,
        "expected_files": [],
        "rollback": None,
    }
    result = sanitize_common_plan_issues([step])
    assert result[0]["verification"] == verification
    assert (
        c2_sandbox_route_admits_verification(result[0]["verification"], tmp_path)
        is accepted
    )


@pytest.mark.parametrize(
    "mode,bridge,admission,enabled,contained",
    [
        ("", "c2b-sandbox", "normal-product-gateway-v1", "true", True),
        ("disposable", "c2b-sandbox", "", "true", True),
        ("", "", "", "true", False),
        ("", "c2b-sandbox", "", "true", False),
        ("", "c2b-sandbox", "normal-product-gateway-v1", "false", False),
        ("disposable", "", "", "true", False),
    ],
)
def test_synthesis_uses_existing_route_resolution(
    monkeypatch, mode, bridge, admission, enabled, contained
):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", mode)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", bridge)
    monkeypatch.setenv("C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", admission)
    monkeypatch.setenv("EXECUTION_ENABLED", enabled)
    result = sanitize_common_plan_issues(
        [
            {
                "description": "Update source",
                "commands": [],
                "ops": [{"op": "write_file", "path": "target.py", "content": "x=1\n"}],
                "expected_files": ["target.py"],
                "verification": None,
            }
        ]
    )
    assert (result[0]["verification"] is None) is contained


def test_protected_product_route_keeps_existence_verification_absent(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "protected-product")
    monkeypatch.setenv("WORKER_ENVIRONMENT", "protected-product")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv("C2_PROTECTED_PRODUCT_EXECUTION_ADMISSION", "topology-c-v1")
    monkeypatch.setenv("CONTROLLED_WORKER_IDENTITY_REQUIRED", "true")
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    result = sanitize_common_plan_issues(
        [
            {
                "description": "Update source",
                "commands": [],
                "ops": [{"op": "write_file", "path": "target.py", "content": "x=1\n"}],
                "expected_files": ["target.py"],
                "verification": None,
            }
        ]
    )
    assert result[0]["verification"] is None
