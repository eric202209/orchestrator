"""P46B-02 normal-product contained execution admission (provider-free).

Before P46B-02 the existing C2 Gateway route was reachable only from the
disposable evaluator Worker or the Topology C protected-product Worker, whose
admission also selects the suspended G1 deployment contract (controlled Worker
identity, release pin, separate authority paths). The normal product Worker
therefore had no contained executable route at all: D1 refuses every local
channel and the Gateway was coupled to that deployment.

``normal_product_contained_execution_mode`` selects only the executable
boundary: every workspace-code channel goes to the existing authenticated
Gateway (attempt authority, bounded snapshot, Host Launcher, no local
fallback). It selects none of the G1 deployment gates. These tests use a
process-creation spy and never reach a Launcher, provider or Worker.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.services.orchestration import worker_boundary
from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.execution.execution_flow import (
    execute_verification_command,
    verification_refusal,
)
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxLocalExecutionRefused,
    refuse_local_execution,
    sandbox_c2_mode_enabled,
)
from app.services.orchestration.validation import candidate_checks

pytestmark = pytest.mark.production_execution_boundary

PYTEST = "python -m pytest -q tests/test_probe.py"
ADMISSION_ENV = "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION"
ADMISSION = "normal-product-gateway-v1"
_MODE_ENV = (
    "WORKER_ISOLATION_MODE",
    "WORKER_ENVIRONMENT",
    "WORKER_BRIDGE_MODE",
    ADMISSION_ENV,
    "C2_PROTECTED_PRODUCT_EXECUTION_ADMISSION",
    "C2_DISPOSABLE_EXECUTION_ADMISSION",
    "SANDBOX_BRIDGE_SOCKET",
    "SANDBOX_BRIDGE_KEY_FILE",
)


class _ForbiddenPopen:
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
def clean_env(monkeypatch):
    for name in _MODE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    return monkeypatch


@pytest.fixture
def admitted_env(clean_env):
    clean_env.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    clean_env.setenv(ADMISSION_ENV, ADMISSION)
    return clean_env


@pytest.fixture
def workspace(tmp_path) -> Path:
    root = tmp_path / "ws"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_probe.py").write_text(
        "def test_probe():\n    assert True\n", encoding="utf-8"
    )
    return root


# --- A. exact admission ------------------------------------------------------------------


def test_admission_requires_the_exact_normal_product_contract(admitted_env):
    mode = worker_boundary.normal_product_contained_execution_mode
    import os

    assert mode(os.environ) is True
    assert sandbox_c2_mode_enabled() is True


@pytest.mark.parametrize(
    "name,value",
    [
        ("WORKER_BRIDGE_MODE", ""),
        ("WORKER_BRIDGE_MODE", "c2b"),
        (ADMISSION_ENV, ""),
        (ADMISSION_ENV, "normal-product-gateway-v2"),
        ("EXECUTION_ENABLED", "false"),
        # Never combined with another isolation contract.
        ("WORKER_ISOLATION_MODE", "disposable-x"),
        ("WORKER_ISOLATION_MODE", "protected-product"),
    ],
)
def test_partial_or_altered_contract_is_not_admitted(admitted_env, name, value):
    import os

    admitted_env.setenv(name, value)
    assert worker_boundary.normal_product_contained_execution_mode(os.environ) is False


def test_current_normal_product_configuration_keeps_d1_refusal(clean_env, no_process):
    assert sandbox_c2_mode_enabled() is False
    with pytest.raises(SandboxLocalExecutionRefused, match="containment_unavailable"):
        refuse_local_execution("local_shell_commands")
    assert no_process == []


def test_admission_value_is_a_worker_authority_input():
    assert ADMISSION_ENV in worker_boundary.WORKER_AUTHORITY_ENV_NAMES


# --- B. deployment decoupling ------------------------------------------------------------


def test_admission_does_not_select_the_g1_deployment_contract(admitted_env):
    from app import celery_app as celery_module

    assert celery_module._controlled_worker_enabled() is False
    import os

    assert worker_boundary.protected_product_execution_mode(os.environ) is False
    assert worker_boundary.disposable_c2_execution_mode(os.environ) is False


# --- C. Gateway is the only executable route; no local fallback -------------------------


def test_trusted_grant_cannot_reopen_local_execution(admitted_env, no_process):
    with sandbox_gateway.trusted_local_workspace_execution():
        assert sandbox_gateway.local_workspace_execution_admitted() is False
        with pytest.raises(SandboxLocalExecutionRefused, match="c2_sandbox_mode"):
            refuse_local_execution("local_shell_commands")
    assert no_process == []


def test_step_verification_without_attempt_context_is_not_started(
    admitted_env, workspace, no_process
):
    result = execute_verification_command(
        project_dir=workspace, command=PYTEST, include_evidence=True
    )

    evidence = result["verification_evidence"]
    assert result["success"] is False
    assert result["sandbox_rejection"] == "trusted_execution_context_missing"
    assert evidence["execution_kind"] == "not_started"
    assert evidence["capture_error"] == "sandbox_gateway_rejected"
    assert verification_refusal(result) is not None
    assert no_process == []


def test_unconfigured_bridge_is_not_started_never_local(
    admitted_env, workspace, no_process
):
    context = sandbox_gateway.SandboxExecutionContext(
        db=None, task_execution_id=1, session_id=1, task_id=1, session_instance_id="s"
    )
    result = execute_verification_command(
        project_dir=workspace,
        command=PYTEST,
        include_evidence=True,
        sandbox_context=context,
    )

    assert result["success"] is False
    assert result["sandbox_rejection"] == "sandbox_bridge_unconfigured"
    assert result["verification_evidence"]["execution_kind"] == "not_started"
    assert verification_refusal(result) is not None
    assert no_process == []


def test_candidate_check_routes_to_gateway_not_local(
    admitted_env, workspace, no_process
):
    with pytest.raises(OSError, match="sandbox_gateway_refused"):
        candidate_checks._execute_command(
            project_dir=workspace, command=PYTEST, timeout_seconds=30
        )
    assert no_process == []


def test_unsupported_command_is_refused_without_a_process(
    admitted_env, workspace, no_process
):
    result = execute_verification_command(
        project_dir=workspace,
        command="python -c 'import os; os.system(\"id\")'",
        include_evidence=True,
    )

    assert result["success"] is False
    assert result["verification_evidence"]["execution_kind"] == "not_started"
    assert no_process == []


# --- D. health reports configuration, never live verification ----------------------------


def test_health_separates_configuration_from_observed_execution(
    admitted_env, db_session, monkeypatch, tmp_path
):
    from app.config import settings
    from app.services.observability.health import _execution_capability_payload

    admitted_env.setattr(settings, "EXECUTION_ENABLED", True)

    payload = _execution_capability_payload()

    assert payload["status"] == "configured"
    assert payload["reason"] == "normal_product_contained_execution_configured"
    assert "live_verified" not in payload
    assert payload["evidence"]["current_readiness"] == "not_checked"
    assert payload["evidence"]["loaded_code_attestation"] == "not_available"

    # A retained Sandbox run is reported as history; other runs are not.
    from app.models import Project, Session, Task, TaskExecution, TaskStatus
    from app.services.orchestration.state import persistence
    from app.services.workspace.control_state_paths import (
        project_control_state_location,
    )

    monkeypatch.setattr(
        "app.services.workspace.system_settings.get_effective_runtime_root",
        lambda db=None: tmp_path,
    )
    project = Project(name="health evidence")
    db_session.add(project)
    db_session.flush()
    session = Session(project_id=project.id, name="s", status="running")
    task = Task(project_id=project.id, title="t", status=TaskStatus.DONE)
    db_session.add_all([session, task])
    db_session.flush()
    execution = TaskExecution(
        session_id=session.id, task_id=task.id, attempt_number=1, status=task.status
    )
    db_session.add(execution)
    db_session.commit()
    assert persistence.latest_contained_execution(db_session) is None
    for kind, ended_at in (("host_sandbox", "T1"), ("not_started", "T2")):
        persistence.append_verification_execution_evidence(
            project_dir=project_control_state_location(
                tmp_path, project.id, db=db_session
            ),
            project_id=project.id,
            session_id=session.id,
            task_id=task.id,
            task_execution_id=execution.id,
            evidence={
                "command": "pytest",
                "execution_kind": kind,
                "ended_at": ended_at,
                "command_execution_status": "completed",
                "process_exit_code": 0,
            },
        )
    assert persistence.latest_contained_execution(db_session) == {
        "task_execution_id": execution.id,
        "observed_at": "T1",
        "command_execution_status": "completed",
        "process_exit_code": 0,
    }


def test_health_without_admission_is_unchanged(clean_env):
    from app.config import settings
    from app.services.observability.health import _execution_capability_payload

    clean_env.setattr(settings, "EXECUTION_ENABLED", True)

    assert _execution_capability_payload()["reason"] == (
        "protected_execution_boundary_unavailable"
    )
