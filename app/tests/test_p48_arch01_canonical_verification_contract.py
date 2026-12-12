"""P48-ARCH-01: one Planning verification contract, no task-specific rewriting."""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.orchestration.execution.execution_flow import (
    execute_verification_command,
    verification_refusal,
)
from app.services.orchestration.phases import planning_verification
from app.services.orchestration.planning import plan_sanitizer
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.validation.rules.core_execution_capability import (
    c2_sandbox_route_admits_verification,
)

FAILING = 'python -c "import sys; sys.exit(1)"'


def _c2(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")


def _uncontained(monkeypatch):
    for name in ("WORKER_ISOLATION_MODE", "WORKER_BRIDGE_MODE"):
        monkeypatch.delenv(name, raising=False)


def _run(command: str, cwd: Path) -> subprocess.CompletedProcess:
    # Engine-built check only; the interpreter token is the test interpreter.
    tokens = shlex.split(command)
    assert tokens[:2] == ["python", "-c"]
    return subprocess.run(
        [sys.executable, "-I", "-c", tokens[2]],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_planning_verification_reexports_the_sanitizer_builders():
    for name in (
        "_python_exists_verification_command",
        "_python_file_contains_verification_command",
        "_contained_verification_route",
    ):
        assert getattr(planning_verification, name) is getattr(plan_sanitizer, name)


@pytest.mark.parametrize(
    "paths",
    [
        ["a.py", "../escape.py"],
        ["a.py", "/etc/hostname"],
        ["a.py", "C:\\x.py"],
        ["../escape.py"],
        [],
    ],
)
def test_exists_check_fails_closed_when_any_target_is_unsafe(paths):
    assert planning_verification._python_exists_verification_command(paths) == FAILING


def test_exists_check_runs_on_safe_targets(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    build = planning_verification._python_exists_verification_command
    assert _run(build(["a.py", " "]), tmp_path).returncode == 0
    assert _run(build(["a.py", "b.py"]), tmp_path).returncode == 1


def test_contains_check_has_one_missing_file_and_unsafe_path_semantics(tmp_path):
    (tmp_path / "a.py").write_text("answer = 42\n")
    build = planning_verification._python_file_contains_verification_command
    assert _run(build("a.py", "answer = 42"), tmp_path).returncode == 0
    assert _run(build("a.py", "answer = 7"), tmp_path).returncode == 1
    missing = _run(build("missing.py", "answer"), tmp_path)
    assert missing.returncode == 1
    assert "Traceback" not in missing.stderr
    assert build("/etc/hostname", "x") == FAILING


def test_weak_grep_verification_is_strengthened_with_the_canonical_builder(
    monkeypatch,
):
    _uncontained(monkeypatch)
    step = {
        "step_number": 1,
        "description": "Write greeting",
        "commands": [],
        "verification": "grep -q hello ./out.txt",
        "expected_files": ["out.txt"],
        "ops": [{"op": "write_file", "path": "out.txt", "content": "hello\n"}],
    }
    strengthened = planning_verification._strengthen_weak_expected_file_verifications(
        [step]
    )
    assert strengthened[0][
        "verification"
    ] == plan_sanitizer._python_file_contains_verification_command("out.txt", "hello")

    _c2(monkeypatch)
    contained = planning_verification._strengthen_weak_expected_file_verifications(
        [step]
    )
    assert contained[0]["verification"] == "grep -q hello ./out.txt"


def test_model_verification_and_content_are_not_rewritten_from_task_wording():
    verification = (
        "python -c \"import pathlib,sys; sys.exit(0 if 'Ready.' in "
        "pathlib.Path('scripts/smoke_status.py').read_text() else 1)\""
    )
    plan = [
        {
            "step_number": 1,
            "description": "Create script",
            "commands": [],
            "verification": verification,
            "rollback": None,
            "expected_files": ["scripts/smoke_status.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "scripts/smoke_status.py",
                    "content": "print('Ready.')\n",
                }
            ],
        }
    ]
    sanitized = sanitize_common_plan_issues(
        plan,
        task_prompt=(
            "Create scripts/smoke_status.py that prints exactly this line: Ready."
        ),
    )
    assert sanitized[0]["verification"] == verification
    assert sanitized[0]["ops"][0]["content"] == "print('Ready.')\n"


def test_sanitizer_does_not_author_test_files_from_task_wording(monkeypatch):
    _uncontained(monkeypatch)
    plan = [
        {
            "step_number": 1,
            "description": "Create tests/test_report.py",
            "commands": [],
            "verification": None,
            "rollback": "rm -f tests/test_report.py",
            "expected_files": ["tests/test_report.py"],
        }
    ]
    sanitized = sanitize_common_plan_issues(
        plan,
        task_prompt=(
            "Add unittest coverage in tests/test_report.py. "
            "Run tools/report.py and stdout equals 'done'."
        ),
    )
    assert "ops" not in sanitized[0]
    assert sanitized[0][
        "verification"
    ] == plan_sanitizer._python_exists_verification_command(["tests/test_report.py"])


def test_c2_route_still_synthesizes_no_unrunnable_presence_check(monkeypatch):
    _c2(monkeypatch)
    plan = [
        {
            "step_number": 1,
            "description": "Write module",
            "commands": [],
            "verification": None,
            "expected_files": ["a.py"],
            "ops": [{"op": "write_file", "path": "a.py", "content": "x = 1\n"}],
        }
    ]
    assert sanitize_common_plan_issues(plan)[0]["verification"] is None


@pytest.mark.production_execution_boundary
def test_format_admission_outside_c2_is_not_an_execution_grant(monkeypatch, tmp_path):
    """Finding C: the route predicate admits the form; the route refuses to run it."""

    _uncontained(monkeypatch)
    (tmp_path / "a.py").write_text("x = 1\n")
    command = plan_sanitizer._python_exists_verification_command(["a.py"])
    assert c2_sandbox_route_admits_verification(command, tmp_path)
    result = execute_verification_command(
        project_dir=tmp_path,
        command=command,
        include_evidence=True,
        check_structured_verification=False,
    )
    assert result["success"] is False
    refusal = verification_refusal(result)
    assert refusal is not None
    assert refusal["capture_error"] == "generated_code_containment_unavailable"


def test_trusted_test_grant_runs_the_same_check_locally(monkeypatch, tmp_path):
    _uncontained(monkeypatch)
    (tmp_path / "a.py").write_text("x = 1\n")
    command = plan_sanitizer._python_exists_verification_command(["a.py"])
    result = execute_verification_command(
        project_dir=tmp_path,
        command=command,
        include_evidence=True,
        check_structured_verification=False,
    )
    assert result["success"] is True
    assert verification_refusal(result) is None
