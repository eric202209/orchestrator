"""P46B-01 fail-closed execution boundary (provider-free).

P46A-01 D1: outside C2 mode the normal Worker ran workspace-controlled code
(step verification, local shell, candidate checks, repair verification) as
local ``shell=True`` subprocesses while ``/health`` declared generated-code
execution unavailable. These tests drive the production entry points with a
process-creation spy and harmless fixtures in ``tmp_path``. They carry the
``production_execution_boundary`` marker, so the suite's explicit trusted
local-execution grant (``app/tests/conftest.py``) is not applied to them.

P46A-01 D2: the configured ``local_openclaw`` Execution role resolves to
``AGENT_RUNTIME`` although OPS-08 refuses every native execution call. The
supported structured configuration is verified here; the active product
configuration is not changed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.config import settings
from app.services.agents.agent_backends import (
    ExecutionTopology,
    get_backend_descriptor,
)
from app.services.orchestration.execution import execution_flow, sandbox_gateway
from app.services.orchestration.execution.execution_flow import (
    execute_verification_command,
    verification_refusal,
)
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxLocalExecutionRefused,
    refuse_local_execution,
)
from app.services.orchestration.phases import execution_local_steps
from app.services.orchestration.validation import candidate_checks

pytestmark = pytest.mark.production_execution_boundary

CONTAINMENT = "generated_code_containment_unavailable"
PYTEST = "python -m pytest -q tests/test_probe.py"


class _ForbiddenPopen:
    """Process-creation spy: records and refuses every child process."""

    calls: list = []

    def __init__(self, args, *a, **kw):
        type(self).calls.append(args)
        raise AssertionError(f"subprocess created: {args!r}")


@pytest.fixture
def no_process(monkeypatch):
    _ForbiddenPopen.calls = []
    monkeypatch.setattr(subprocess, "Popen", _ForbiddenPopen)
    return _ForbiddenPopen.calls


@pytest.fixture
def normal_worker_env(monkeypatch):
    for name in ("WORKER_ISOLATION_MODE", "WORKER_BRIDGE_MODE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def workspace(tmp_path, normal_worker_env) -> Path:
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_probe.py").write_text(
        "def test_probe():\n    assert True\n", encoding="utf-8"
    )
    return root


def _assert_containment_refusal(result):
    evidence = result["verification_evidence"]
    assert result["success"] is False
    assert evidence["execution_kind"] == "not_started"
    assert evidence["command_execution_status"] == "rejected"
    assert evidence["capture_error"] == CONTAINMENT
    refusal = verification_refusal(result)
    assert refusal is not None
    assert refusal["refusal_class"] == "runtime_admission"
    assert refusal["reason"] == CONTAINMENT


# --- A. normal non-C2 executable channels fail closed -------------------------------


def test_step_verification_is_refused_before_process_creation(workspace, no_process):
    result = execute_verification_command(
        project_dir=workspace, command=PYTEST, include_evidence=True
    )

    _assert_containment_refusal(result)
    assert no_process == []


@pytest.mark.parametrize(
    "command",
    [
        PYTEST,
        "python -m py_compile src/demo.py",
    ],
)
def test_simple_verification_step_is_refused(workspace, no_process, command):
    result = execution_local_steps._execute_simple_verification_step(
        project_dir=workspace, commands=[command], verification_command=command
    )

    assert result["status"] == "failed"
    assert result["verification_refusal"]["reason"] == CONTAINMENT
    assert no_process == []


def test_local_shell_step_is_refused(workspace, no_process):
    with pytest.raises(SandboxLocalExecutionRefused, match=CONTAINMENT):
        execution_local_steps._execute_local_shell_commands_step(
            project_dir=workspace,
            commands=["mkdir -p pkg"],
            verification_command="",
        )

    assert no_process == []
    assert not (workspace / "pkg").exists()


def test_candidate_check_command_is_refused_as_not_started(workspace, no_process):
    with pytest.raises(OSError, match=CONTAINMENT):
        candidate_checks._execute_command(
            project_dir=workspace, command=PYTEST, timeout_seconds=30
        )

    assert no_process == []


@pytest.mark.parametrize(
    "route",
    [
        "recovery_command_runner",
        "local_shell_commands",
        "incremental_direct_write_and_verify",
        "deterministic_patch_add_missing_import",
    ],
)
def test_local_execution_routes_are_refused(normal_worker_env, route):
    with pytest.raises(SandboxLocalExecutionRefused, match=f"{CONTAINMENT}:{route}"):
        refuse_local_execution(route)


def test_deterministic_patch_is_refused_without_mutation(workspace, no_process):
    from app.services.orchestration.operations.patch_python import add_missing_import

    target = workspace / "src" / "demo.py"
    with pytest.raises(SandboxLocalExecutionRefused, match=CONTAINMENT):
        add_missing_import(target, "import os")

    assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert no_process == []


def test_incremental_flow_is_refused(normal_worker_env):
    from app.services.orchestration.phases.incremental_flow import (
        attempt_incremental_execution,
    )

    with pytest.raises(SandboxLocalExecutionRefused, match=CONTAINMENT):
        attempt_incremental_execution(ctx=object(), task_description="create x.py")


def test_partial_protected_identity_does_not_admit_local_execution(
    workspace, no_process, monkeypatch
):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "protected-product")
    monkeypatch.setenv("WORKER_ENVIRONMENT", "protected-product")

    result = execute_verification_command(
        project_dir=workspace, command=PYTEST, include_evidence=True
    )

    _assert_containment_refusal(result)
    assert no_process == []


def test_provider_free_mode_is_not_trusted(workspace, no_process, monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_PROVIDER_FREE_MODE", "1")

    result = execute_verification_command(
        project_dir=workspace, command=PYTEST, include_evidence=True
    )

    _assert_containment_refusal(result)
    assert no_process == []


# --- B. non-executable inspection stays available, without workspace helpers --------


def _install_workspace_helper(workspace: Path, name: str) -> Path:
    marker = workspace.parent / f"{name}-helper-ran"
    helper = workspace / ".venv" / "bin" / name
    helper.parent.mkdir(parents=True)
    helper.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    helper.chmod(0o755)
    return marker


def test_inspection_runs_without_workspace_controlled_helpers(workspace):
    marker = _install_workspace_helper(workspace, "ls")

    result = execute_verification_command(
        project_dir=workspace,
        command="ls src",
        include_evidence=True,
        check_structured_verification=False,
    )

    assert result["success"] is True
    assert "demo.py" in result["output"]
    assert not marker.exists()


def test_inspection_step_and_portable_cat_remain_available(workspace):
    result = execution_local_steps._execute_read_only_inspection_step(
        project_dir=workspace, commands=["cat src/demo.py", "ls src"]
    )

    assert result["status"] == "completed"
    assert "VALUE = 1" in result["output"]
    assert "demo.py" in result["output"]


@pytest.mark.parametrize(
    "command",
    [
        "find . -exec true {} +",
        "find . -execdir true {} +",
        "find . -name x -delete",
        "find . -fprint out.txt",
        "rg --pre ./x.sh VALUE src/",
        "rg --pre=./x.sh VALUE src/",
    ],
)
def test_executing_inspection_forms_are_not_read_only(command):
    assert not execution_local_steps._is_read_only_inspection_command(command)


@pytest.mark.parametrize(
    "command", ["ls", "find . -name '*.py'", "grep -n VALUE src/demo.py", "rg --files"]
)
def test_read_only_inspection_forms_are_unchanged(command):
    assert execution_local_steps._is_read_only_inspection_command(command)


# --- F. lifecycle: refusal is typed, terminal, and invokes no model -----------------


def test_refused_step_verification_ends_without_debug_repair(
    db_session, tmp_path, monkeypatch, normal_worker_env, no_process
):
    from app.tests.test_p44_core01_typed_refusal_routing import _loop, _run

    ctx, execution, runtime, debug_runtime, restores, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification="python -m pytest tests/test_demo.py -q",
    )

    result = _run(ctx)

    assert result["status"] == "failed", result
    assert result["reason"] == "verification_runtime_admission_refused"
    assert result["verification_refusal"]["reason"] == CONTAINMENT
    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert restores == ["verification_runtime_admission_refused"]
    assert no_process == []
    db_session.refresh(execution)
    assert execution.failure_category == "runtime_error"
    assert execution.status != "completed"


def test_ops_only_step_keeps_its_authoritative_success(
    db_session, tmp_path, monkeypatch, normal_worker_env, no_process
):
    from app.tests.test_p44_core01_typed_refusal_routing import _loop, _run

    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session, tmp_path, monkeypatch, verification=""
    )

    result = _run(ctx)

    assert result["status"] != "failed", result
    assert (project_dir / "src" / "demo.py").read_text() == "VALUE = 3\n"
    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert no_process == []


def test_route_refusal_is_not_a_repairable_coding_failure():
    from app.services.orchestration.recovery.failure_classifier import (
        FailureClassifier,
    )

    event = FailureClassifier.classify(
        exc=SandboxLocalExecutionRefused(f"{CONTAINMENT}:local_shell_commands"),
        session_id=1,
        task_id=1,
    )

    assert event.failure_class == "execution_route_refused"


# --- C. existing contained route --------------------------------------------------------


def test_c2_route_still_reaches_gateway_even_inside_trusted_context(
    workspace, no_process, monkeypatch
):
    trusted = getattr(sandbox_gateway, "trusted_local_workspace_execution")
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")

    with trusted():
        result = execute_verification_command(
            project_dir=workspace, command=PYTEST, include_evidence=True
        )
        with pytest.raises(SandboxLocalExecutionRefused, match="c2_sandbox_mode"):
            refuse_local_execution("local_shell_commands")

    assert result["verification_evidence"]["capture_error"] == (
        "sandbox_gateway_rejected"
    )
    assert result["sandbox_rejection"] == "trusted_execution_context_missing"
    assert no_process == []


# --- D. trusted compatibility is explicit and unreachable from the product --------------


def test_explicit_trusted_context_runs_controlled_fixture(workspace):
    trusted = getattr(sandbox_gateway, "trusted_local_workspace_execution")

    with trusted():
        assert sandbox_gateway.local_workspace_execution_admitted()
        result = execute_verification_command(
            project_dir=workspace, command=PYTEST, include_evidence=True
        )
    assert not sandbox_gateway.local_workspace_execution_admitted()

    assert result["success"] is True
    assert result["verification_evidence"]["execution_kind"] == "subprocess"


def test_trusted_grant_is_not_referenced_by_product_code():
    app_root = Path(execution_flow.__file__).resolve().parents[3]
    referencing = sorted(
        str(path.relative_to(app_root))
        for path in app_root.rglob("*.py")
        if "tests" not in path.relative_to(app_root).parts
        and "trusted_local_workspace_execution" in path.read_text(encoding="utf-8")
    )

    assert referencing == ["services/orchestration/execution/sandbox_gateway.py"]


# --- E. D2: supported structured Execution configuration --------------------------------


def test_local_openclaw_execution_role_advertises_native_runtime(
    db_session, monkeypatch
):
    from app.services.agents.agent_runtime import resolve_execution_topology_for_role

    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "local_openclaw")

    assert (
        resolve_execution_topology_for_role(db_session)
        is ExecutionTopology.AGENT_RUNTIME
    )
    with pytest.raises(SandboxLocalExecutionRefused):
        sandbox_gateway.require_protected_provider_execution(
            backend_name="local_openclaw",
            backend_role="execution",
            supports_tool_execution=get_backend_descriptor(
                "local_openclaw"
            ).capabilities.supports_tool_execution,
        )


def test_structured_execution_configuration_is_route_faithful(
    db_session, monkeypatch, workspace
):
    from app.services.agents.agent_runtime import resolve_execution_topology_for_role
    from app.services.orchestration.validation.rules.core_execution_capability import (
        plan_steps_with_unsupported_commands,
        plan_steps_without_execution_channel,
    )

    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "openai_chat_completions")
    topology = resolve_execution_topology_for_role(db_session)
    assert topology is ExecutionTopology.STRUCTURED_ORCHESTRATOR

    valid = [
        {
            "step_number": 1,
            "description": "Update demo value",
            "commands": [],
            "verification": "python -m pytest -q tests/test_probe.py",
            "ops": [
                {"op": "write_file", "path": "src/demo.py", "content": "VALUE = 2\n"}
            ],
            "expected_files": ["src/demo.py"],
        }
    ]
    native_only = [dict(valid[0], commands=["npm install left-pad > log.txt"])]

    for rule in (
        plan_steps_without_execution_channel,
        plan_steps_with_unsupported_commands,
    ):
        assert rule(valid, project_dir=workspace, execution_topology=topology) == {}
    assert plan_steps_without_execution_channel(
        native_only, project_dir=workspace, execution_topology=topology
    ) == {1: ["npm install left-pad > log.txt"]}
    assert (
        plan_steps_without_execution_channel(
            native_only,
            project_dir=workspace,
            execution_topology=ExecutionTopology.AGENT_RUNTIME,
        )
        == {}
    )
    sandbox_gateway.require_protected_provider_execution(
        backend_name="openai_chat_completions",
        backend_role="execution",
        supports_tool_execution=get_backend_descriptor(
            "openai_chat_completions"
        ).capabilities.supports_tool_execution,
    )
