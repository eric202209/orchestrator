"""P44-CORE-01 A1: Plan admission and the Planning contract follow the C2 route.

In C2 mode the execution route has exactly one command channel: verification
through the Sandbox Gateway (literal ``sys.exit`` or admitted pytest). A
read-only inspection step is sent to the same Gateway and refused with
``unsupported_operation``; a safe-shell step raises
``SandboxLocalExecutionRefused``. P43-PRODUCT-25A-R1 aligned only the
verification forms. Before this correction, admission and the contract still
accepted and advertised the inspection and safe-shell forms.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.agents.agent_backends import (
    ExecutionTopology,
    get_backend_descriptor,
)
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxLocalExecutionRefused,
    sandbox_c2_mode_enabled,
)
from app.services.orchestration.phases.execution_local_steps import (
    _execute_local_shell_commands_step,
    _execute_read_only_inspection_step,
)
from app.services.orchestration.validation.rules.core_execution_capability import (
    local_executor_command_examples,
    plan_steps_with_unsupported_commands,
    plan_steps_without_execution_channel,
    render_planning_execution_capability_contract,
)
from app.tests.test_p43_product25a_r1_c2_verification_admission import (
    INIT,
    PAGING,
    _u3_plan,
    _validate,
    _with_verification,
)

STRUCTURED = ExecutionTopology.STRUCTURED_ORCHESTRATOR
PYTEST = "python -m pytest tests/test_page_window_acceptance.py -q"
INSPECTION_FORMS = (
    "ls",
    "pwd",
    "cat pagekit/paging.py",
    "rg page_numbers pagekit/links.py",
    "grep page_numbers pagekit/links.py",
)
NON_MUTATING_SHELL_FORMS = ("echo done", "printf done")
MUTATING_SHELL_FORMS = (
    "mkdir build",
    "touch build/marker.txt",
    "cp pagekit/links.py pagekit/links_copy.py",
    "mv pagekit/links.py pagekit/links2.py",
)


@pytest.fixture
def c2_mode(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)


def test_protected_product_uses_the_existing_c2_gateway(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "protected-product")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv("WORKER_ENVIRONMENT", "protected-product")
    monkeypatch.setenv("C2_PROTECTED_PRODUCT_EXECUTION_ADMISSION", "topology-c-v1")
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    monkeypatch.setenv("CONTROLLED_WORKER_IDENTITY_REQUIRED", "true")
    assert sandbox_c2_mode_enabled()


@pytest.fixture
def pagekit(tmp_path: Path) -> Path:
    """The vendored U3 baseline shape (P43-PRODUCT-25A-R1)."""

    (tmp_path / "pagekit").mkdir()
    (tmp_path / "pagekit" / "__init__.py").write_text(INIT, encoding="utf-8")
    (tmp_path / "pagekit" / "paging.py").write_text(PAGING, encoding="utf-8")
    (tmp_path / "pagekit" / "links.py").write_text(
        "def page_numbers(page):\n    return []\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_page_window_acceptance.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )
    return tmp_path


def _runtime():
    return SimpleNamespace(
        backend_descriptor=get_backend_descriptor("openai_chat_completions")
    )


def _plan_with_command_step(command: str) -> list[dict]:
    plan = _with_verification(_u3_plan(), PYTEST)
    plan.append(
        {
            "step_number": 0,
            "description": "Check the result",
            "commands": [command],
            "verification": PYTEST,
            "rollback": None,
            "expected_files": [],
            "ops": [],
        },
    )
    for number, step in enumerate(plan, start=1):
        step["step_number"] = number
    return plan


# --- Route facts this correction relies on (unchanged) ------------------------


@pytest.mark.parametrize("command", INSPECTION_FORMS)
def test_c2_route_refuses_inspection_steps(c2_mode, pagekit, command):
    result = _execute_read_only_inspection_step(
        project_dir=pagekit, commands=[command], execution_topology=STRUCTURED
    )

    assert result is not None
    assert result["status"] == "failed"
    assert "unsupported_operation" in result["error"]


@pytest.mark.parametrize("command", NON_MUTATING_SHELL_FORMS + MUTATING_SHELL_FORMS)
def test_c2_route_refuses_safe_shell_steps(c2_mode, pagekit, command):
    (pagekit / "build").mkdir(exist_ok=True)
    with pytest.raises(SandboxLocalExecutionRefused):
        _execute_local_shell_commands_step(
            project_dir=pagekit,
            commands=[command],
            verification_command="",
            execution_topology=STRUCTURED,
        )


# --- A1: admission ----------------------------------------------------------------


@pytest.mark.parametrize("command", INSPECTION_FORMS + NON_MUTATING_SHELL_FORMS)
def test_c2_admission_rejects_inspection_and_shell_command_steps(
    c2_mode, pagekit, command
):
    plan = _plan_with_command_step(command)

    assert plan_steps_with_unsupported_commands(
        plan, project_dir=pagekit, execution_topology=STRUCTURED
    ) == {4: [command]}
    verdict = _validate(plan, pagekit)
    assert verdict.status != "accepted"
    assert any(command in reason for reason in verdict.reasons), verdict.reasons


@pytest.mark.parametrize("command", MUTATING_SHELL_FORMS)
def test_c2_admission_rejects_mutating_shell_command_steps(c2_mode, pagekit, command):
    plan = _plan_with_command_step(command)

    assert plan_steps_without_execution_channel(
        plan, project_dir=pagekit, execution_topology=STRUCTURED
    ) == {4: [command]}
    assert _validate(plan, pagekit).status != "accepted"


def test_c2_mixed_step_command_is_not_hidden_by_ops_or_verification(c2_mode, pagekit):
    plan = _with_verification(_u3_plan(), PYTEST)
    plan[0]["commands"] = ["ls"]

    assert plan_steps_with_unsupported_commands(
        plan, project_dir=pagekit, execution_topology=STRUCTURED
    ) == {1: ["ls"]}
    assert _validate(plan, pagekit).status != "accepted"


# --- A1: the Planning contract -----------------------------------------------------


def test_c2_contract_advertises_no_inspection_or_shell_channel(c2_mode, pagekit):
    inspections, verifications = local_executor_command_examples(pagekit)
    contract = render_planning_execution_capability_contract(
        runtime_service=_runtime(), project_dir=pagekit
    )

    assert inspections == []
    assert verifications[:2] == ["pytest -q tests", "python -m pytest -q tests"]
    for unavailable in (
        "rg --files",
        "Local inspection forms admitted",
        "safe local shell",
        "Inline Python `-c` is limited",
        "admitted inspection commands may share a step",
    ):
        assert unavailable not in contract, unavailable
    assert "python -m pytest" in contract
    assert "Files change only through `ops`" in contract


# --- Controls ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [PYTEST, "pytest -q tests", 'python -c "import sys; sys.exit(0)"'],
)
def test_c2_still_admits_sandbox_verification_command_steps(c2_mode, pagekit, command):
    plan = _plan_with_command_step(command)

    assert (
        plan_steps_with_unsupported_commands(
            plan, project_dir=pagekit, execution_topology=STRUCTURED
        )
        == {}
    )


def test_c2_still_admits_ops_with_sandbox_verification(c2_mode, pagekit):
    plan = _with_verification(_u3_plan(), PYTEST)

    assert _validate(plan, pagekit).status == "accepted"


@pytest.mark.parametrize("command", INSPECTION_FORMS + NON_MUTATING_SHELL_FORMS)
def test_local_mode_admission_is_unchanged(local_mode, pagekit, command):
    plan = _plan_with_command_step(command)

    assert (
        plan_steps_with_unsupported_commands(
            plan, project_dir=pagekit, execution_topology=STRUCTURED
        )
        == {}
    )
    verdict = _validate(plan, pagekit)
    assert verdict.status == "accepted", verdict.reasons


def test_local_mode_mutating_shell_admission_is_unchanged(local_mode, pagekit):
    plan = _plan_with_command_step("mkdir build")

    assert (
        plan_steps_without_execution_channel(
            plan, project_dir=pagekit, execution_topology=STRUCTURED
        )
        == {}
    )


def test_local_mode_contract_is_unchanged(local_mode, pagekit):
    inspections, _ = local_executor_command_examples(pagekit)
    contract = render_planning_execution_capability_contract(
        runtime_service=_runtime(), project_dir=pagekit
    )

    assert inspections[:2] == ["rg --files .", "ls"]
    assert "Local inspection forms admitted by this executor: rg --files .; ls" in (
        contract
    )
    assert "safe local shell commands keep their own admission rules" in contract
