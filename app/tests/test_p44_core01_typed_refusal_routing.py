"""P44-CORE-01 G3 and Debug Repair route admission (provider-free).

Every refusal producer of ``execute_verification_command`` writes a typed
evidence record (``command_execution_status="rejected"``,
``execution_kind="not_started"``, ``capture_error``) and the C2 route adds
``sandbox_rejection``. Before this correction ``assess_step_execution``
reduced a refusal to "Step verification command failed ...", which
``classify_debug_failure`` turned into the Debug-Repair-eligible
``completion_validation_failed``. So source-editing Debug Repair was sent a
failure no source edit could resolve (the P43-PRODUCT-25A U3 path).

The C2 loop tests drive the production ``execute_step_loop`` in C2 mode with
a fake Sandbox Gateway (no Launcher, no Docker). Offline there is no Worker
lifecycle, so the C2 per-op file authority check is replaced by the caller's
own reservation check, as in the P43-PRODUCT-25A-R1 component replay. The
fake runtimes record every provider-facing prompt; none reaches a provider.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from app.models import Session as SessionModel
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.orchestration.diagnostics.debug_feedback import (
    ELIGIBLE_DEBUG_FAILURE_CLASSES,
    build_debug_feedback_envelope,
)
from app.services.orchestration.execution import execution_flow, sandbox_gateway
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxAuthorityError,
    SandboxGatewayOutcome,
    SandboxLocalExecutionRefused,
)
from app.services.orchestration.phases.execution_loop import execute_step_loop
from app.services.orchestration.recovery.failure_classifier import FailureClassifier
from app.services.orchestration.recovery.recovery_policy import RECOVERY_POLICY_V1
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from app.services.sandbox_bridge.contract import ExecutionResult
from app.tests.test_phase7f_debug_feedback import (
    _extract_structured_text,
    _FakeDebugRepairRuntime,
    _install_role_owned_debug_runtime,
    _make_run_context,
    _normalize_step,
)

PYTEST = "python -m pytest tests/test_demo.py -q"
SYS_EXIT_1 = 'python -c "import sys; sys.exit(1)"'
FAILED_PYTEST = "FAILED tests/test_demo.py::test_value - AssertionError: assert 3 == 1"


def _ops_fix(verification: str, new: str = "VALUE = 1\n") -> dict:
    return {
        "output": (
            '[{"diagnosis": "Scripted.", "repair_type": "ops_fix", "ops": [{"op": "replace_in_file", '
            '"path": "src/demo.py", "old": "VALUE = 3\\n", "new": '
            + repr(new).replace("'", '"')
            + '}], "verification_command": "'
            + verification.replace('"', '\\"')
            + '"}]'
        )
    }


class _StructuredRuntime:
    """The no-tools Execution runtime; any prompt to it is a provider call."""

    backend_descriptor = get_backend_descriptor("openai_chat_completions")

    def __init__(self):
        self.prompts = []

    async def execute_task(self, prompt, timeout_seconds=None, **kwargs):
        self.prompts.append(str(prompt))
        return {"status": "failed", "output": "", "error": "unexpected prompt"}

    def reports_context_overflow(self, result):
        return False

    def get_backend_metadata(self):
        return {"backend": "fake", "model_family": "test"}


class _FakeGateway:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def _next(self, kind, payload):
        self.calls.append((kind, payload))
        outcome = self.outcomes.pop(0)
        return outcome() if callable(outcome) else outcome

    def execute_pytest(self, context, pytest_args, project_dir, timeout, **kwargs):
        return self._next("pytest", list(pytest_args))

    def execute_python(self, context, script, timeout_seconds):
        return self._next("python", script)


def _result(status: str, exit_code, stdout: str = "") -> SandboxGatewayOutcome:
    return SandboxGatewayOutcome(
        True,
        None,
        ExecutionResult(
            request_id=str(uuid.uuid4()),
            execution_status=status,
            exit_code=exit_code,
            stdout=stdout,
            stderr="",
            duration=0.1,
        ),
    )


@pytest.fixture
def c2_env(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    # Offline there is no Worker lifecycle for the per-op attempt check.
    monkeypatch.setattr(
        sandbox_gateway,
        "c2_structured_file_ops_authority_check",
        lambda project_dir, *, accepted_path_authority, authority_check, attempt_context: authority_check,
    )


def _loop(
    db_session,
    tmp_path,
    monkeypatch,
    *,
    verification,
    debug_responses=(),
    step_changes=None,
):
    runtime = _StructuredRuntime()
    debug_runtime = _FakeDebugRepairRuntime(list(debug_responses))
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={
            "description": "Fix the demo value",
            "commands": [],
            "verification": verification,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/demo.py",
                    "old": "VALUE = 2\n",
                    "new": "VALUE = 3\n",
                }
            ],
            **(step_changes or {}),
        },
    )
    project_dir = Path(ctx.orchestration_state.project_dir)
    (project_dir / "src").mkdir(parents=True, exist_ok=True)
    (project_dir / "src" / "demo.py").write_text("VALUE = 2\n", encoding="utf-8")
    (project_dir / "tests").mkdir(exist_ok=True)
    (project_dir / "tests" / "test_demo.py").write_text(
        "from src.demo import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    restores = []
    ctx.restore_workspace_snapshot_if_needed = restores.append
    return ctx, execution, runtime, debug_runtime, restores, project_dir


def _run(ctx):
    return execute_step_loop(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )


def _gateway(monkeypatch, outcomes):
    gateway = _FakeGateway(outcomes)
    monkeypatch.setattr(
        sandbox_gateway.SandboxExecutionGateway,
        "from_environment",
        classmethod(lambda cls: gateway),
    )
    return gateway


# --- G3: a refused verification never reaches a model -------------------------------


@pytest.mark.parametrize(
    ("outcome", "refusal_class", "reason", "category"),
    [
        (
            SandboxGatewayOutcome(False, "stale_attempt"),
            "authority",
            "verification_authority_refused",
            "runtime_error",
        ),
        (
            SandboxGatewayOutcome(False, "late_result:dispatch_fence_changed"),
            "authority",
            "verification_authority_refused",
            "runtime_error",
        ),
        (
            SandboxGatewayOutcome(False, "host_unavailable"),
            "infrastructure",
            "verification_infrastructure_unavailable",
            "runtime_error",
        ),
        (
            SandboxGatewayOutcome(True, None, None),
            "infrastructure",
            "verification_infrastructure_unavailable",
            "runtime_error",
        ),
        (
            SandboxGatewayOutcome(False, "snapshot_file_count_exceeded"),
            "runtime_admission",
            "verification_runtime_admission_refused",
            "runtime_error",
        ),
    ],
)
def test_c2_gateway_refusal_ends_without_debug_repair(
    db_session,
    tmp_path,
    monkeypatch,
    c2_env,
    outcome,
    refusal_class,
    reason,
    category,
):
    gateway = _gateway(monkeypatch, [outcome])
    ctx, execution, runtime, debug_runtime, restores, project_dir = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )

    result = _run(ctx)

    assert debug_runtime.prompts == []
    assert runtime.prompts == []
    assert result["status"] == "failed", result
    assert result["reason"] == reason
    assert result["verification_refusal"]["refusal_class"] == refusal_class
    assert len(gateway.calls) == 1
    assert restores == [reason]
    db_session.refresh(execution)
    assert execution.failure_category == category


def test_c2_bridge_unconfigured_is_a_runtime_admission_refusal(
    db_session, tmp_path, monkeypatch, c2_env
):
    def unconfigured(cls):
        raise SandboxAuthorityError("sandbox_bridge_unconfigured")

    monkeypatch.setattr(
        sandbox_gateway.SandboxExecutionGateway,
        "from_environment",
        classmethod(unconfigured),
    )
    ctx, _, runtime, debug_runtime, restores, _ = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )

    result = _run(ctx)

    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert result["reason"] == "verification_runtime_admission_refused"
    assert result["verification_refusal"]["reason"] == "sandbox_bridge_unconfigured"


def test_c2_unsupported_verification_ends_without_debug_repair(
    db_session, tmp_path, monkeypatch, c2_env
):
    """The U3 failure class, injected after admission (labelled diagnostic)."""

    gateway = _gateway(monkeypatch, [])
    ctx, execution, runtime, debug_runtime, restores, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification="python -m py_compile src/demo.py",
    )

    result = _run(ctx)

    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert gateway.calls == []
    assert result["reason"] == "verification_unsupported_operation"
    assert result["verification_refusal"] == {
        "refusal_class": "unsupported_operation",
        "reason": "unsupported_operation",
        "capture_error": "sandbox_gateway_rejected",
        "command": "python -m py_compile src/demo.py",
    }
    assert restores == ["verification_unsupported_operation"]
    db_session.refresh(execution)
    assert execution.failure_category == "validation_failure"


def test_c2_refusal_after_a_committed_stop_cancels(
    db_session, tmp_path, monkeypatch, c2_env
):
    holder = {}

    def stop_then_refuse():
        session = db_session.get(SessionModel, holder["session_id"])
        session.status = "stopped"
        db_session.commit()
        return SandboxGatewayOutcome(False, "session_not_running")

    _gateway(monkeypatch, [stop_then_refuse])
    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )
    holder["session_id"] = ctx.session_id

    result = _run(ctx)

    assert result["status"] == "cancelled", result
    assert debug_runtime.prompts == [] and runtime.prompts == []


def test_structured_capability_refusal_ends_without_debug_repair(
    db_session, tmp_path, monkeypatch
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    ctx, _, runtime, debug_runtime, restores, _ = _loop(
        db_session, tmp_path, monkeypatch, verification="make check"
    )

    result = _run(ctx)

    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert result["reason"] == "verification_unsupported_operation"
    assert result["verification_refusal"]["capture_error"] == (
        "structured_verification_capability_rejected"
    )


def test_c2_inspection_step_refusal_ends_without_any_model_call(
    db_session, tmp_path, monkeypatch, c2_env
):
    """An inspection step reaching the C2 route (admission bypassed here)."""

    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification="",
        step_changes={"commands": ["ls"], "ops": []},
    )

    result = _run(ctx)

    assert debug_runtime.prompts == [] and runtime.prompts == []
    assert result["reason"] == "verification_unsupported_operation"


# --- Assessment-level producers ---------------------------------------------------------


def _assess(project_dir, step, sandbox_context=None):
    return execution_flow.assess_step_execution(
        db=None,
        session_id=1,
        task_id=1,
        project_dir=project_dir,
        step=step,
        step_result={"status": "completed", "output": "", "files_changed": []},
        step_started_at=None,
        validation_profile="implementation",
        sandbox_context=sandbox_context,
    )


def _ops_step(tmp_path, verification):
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    return {
        "description": "x",
        "commands": [],
        "verification": verification,
        "expected_files": [],
        "ops": [
            {"op": "replace_in_file", "path": "src/demo.py", "old": "a", "new": "b"}
        ],
    }


def test_c2_missing_trusted_context_is_typed(c2_env, tmp_path):
    assessment = _assess(tmp_path, _ops_step(tmp_path, PYTEST))

    assert assessment.step_status == "failed"
    assert "Step verification command failed" in assessment.error_message
    assert assessment.verification_refusal["reason"] == (
        "trusted_execution_context_missing"
    )
    assert assessment.verification_refusal["refusal_class"] == "runtime_admission"


def test_workspace_boundary_refusal_is_typed(tmp_path, monkeypatch):
    """Labelled: the producer's exact record, since admission blocks the form."""

    def boundary(**kwargs):
        evidence = execution_flow._verification_evidence_record(
            declared_command=kwargs["command"],
            executed_command=kwargs["command"],
            command_execution_status="rejected",
            verification_status="failed",
            process_exit_code=None,
            started_at=None,
            ended_at=None,
            duration_seconds=None,
            stdout_bytes=None,
            stderr_bytes=None,
            output_text="",
            execution_kind="not_started",
            capture_error="workspace_boundary_rejected",
        )
        return {
            "success": False,
            "command": kwargs["command"],
            "returncode": 2,
            "output": "cd escapes the workspace",
            "verification_evidence": evidence,
        }

    monkeypatch.setattr(execution_flow, "execute_verification_command", boundary)
    assessment = _assess(tmp_path, _ops_step(tmp_path, PYTEST))

    assert assessment.verification_refusal["refusal_class"] == "workspace_boundary"


def test_envelope_class_follows_the_typed_refusal():
    refusal = {"refusal_class": "unsupported_operation", "reason": "x"}
    kwargs = dict(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command="python -m py_compile a.py",
        stderr="Step verification command failed (`python -m py_compile a.py`)",
    )

    untyped = build_debug_feedback_envelope(**kwargs)
    typed = build_debug_feedback_envelope(**kwargs, verification_refusal=refusal)

    assert untyped.failure_class == "completion_validation_failed"
    assert typed.failure_class == "verification_refused_unsupported_operation"
    assert not typed.eligible_for_debug_repair


def test_every_attempt_authority_reason_is_classified_as_authority():
    source = Path(sandbox_gateway.__file__).read_text(encoding="utf-8")
    start = source.index("def resolve_attempt_authority")
    end = source.index("\nclass SandboxExecutionGateway")
    reasons = set(
        re.findall(r'SandboxAuthorityError\("([a-z_]+)"\)', source[start:end])
    )

    assert reasons
    for reason in reasons:
        assert (
            execution_flow._verification_refusal_class(
                "sandbox_gateway_rejected", reason
            )
            == "authority"
        ), reason


# --- Exception path: SandboxLocalExecutionRefused -----------------------------------------


def test_c2_shell_step_raises_the_route_refusal(
    db_session, tmp_path, monkeypatch, c2_env
):
    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification="",
        step_changes={"commands": ["mkdir build"], "ops": []},
    )

    with pytest.raises(SandboxLocalExecutionRefused):
        _run(ctx)
    assert debug_runtime.prompts == [] and runtime.prompts == []


def test_route_refusal_exception_is_terminal_without_reflection():
    calls = []
    event = FailureClassifier.classify(
        SandboxLocalExecutionRefused(
            "c2_sandbox_mode_refuses_local_execution:local_shell_commands"
        )
    )

    decision = RecoveryStrategyRegistry.route(
        event,
        project_dir=None,
        session_id=None,
        task_id=None,
        orchestration_state=None,
        llm_callable=lambda prompt: calls.append(prompt) or "NO_RECOVERY_POSSIBLE",
    )

    assert event.failure_class == "execution_route_refused"
    assert RECOVERY_POLICY_V1["execution_route_refused"].strategy == "terminal"
    assert decision.strategy == "terminal"
    assert calls == []


# --- Part E: a repair cannot introduce a verification the route refuses ---------------
# P46C-05A: an ops repair reruns the accepted verification; the answer's is not read.


def test_c2_repair_with_refused_verification_reruns_the_accepted_one(
    db_session, tmp_path, monkeypatch, c2_env
):
    gateway = _gateway(
        monkeypatch,
        [
            _result("EXECUTION_FAILED", 1, FAILED_PYTEST),
            _result("SUCCESS", 0, "1 passed"),
        ],
    )
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=[
            _ops_fix("python3 -m py_compile src/demo.py", "VALUE = 1  # repaired\n")
        ],
    )

    result = _run(ctx)

    assert len(debug_runtime.prompts) == 1
    assert runtime.prompts == []
    assert result["status"] == "completed", result
    assert "# repaired" in (project_dir / "src" / "demo.py").read_text()
    assert len(gateway.calls) == 2
    assert gateway.calls[0] == gateway.calls[1]


# --- Negative controls: executed failures keep their repair route ---------------------


def test_c2_executed_pytest_failure_still_reaches_debug_repair(
    db_session, tmp_path, monkeypatch, c2_env
):
    gateway = _gateway(
        monkeypatch,
        [
            _result("EXECUTION_FAILED", 1, FAILED_PYTEST),
            _result("SUCCESS", 0, "1 passed"),
        ],
    )
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=[_ops_fix(PYTEST)],
    )

    result = _run(ctx)

    assert len(debug_runtime.prompts) == 1
    assert runtime.prompts == []
    assert result["status"] == "completed", result
    assert (project_dir / "src" / "demo.py").read_text() == "VALUE = 1\n"
    assert [kind for kind, _ in gateway.calls] == ["pytest", "pytest"]


@pytest.mark.parametrize(
    ("verification", "outcome"),
    [
        (
            PYTEST,
            _result(
                "EXECUTION_FAILED",
                2,
                "ERROR collecting tests/test_demo.py\nModuleNotFoundError: No module named 'src.demo2'",
            ),
        ),
        (SYS_EXIT_1, _result("EXECUTION_FAILED", 1)),
        (PYTEST, _result("TIMEOUT", None)),
    ],
    ids=["collection_error", "sys_exit_1", "timeout"],
)
def test_c2_executed_failures_keep_their_existing_classification(
    db_session, tmp_path, monkeypatch, c2_env, verification, outcome
):
    _gateway(monkeypatch, [outcome])
    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=verification,
        debug_responses=[{"output": "not json"}],
    )

    result = _run(ctx)

    assert len(debug_runtime.prompts) == 1
    assert result["status"] == "failed"
    assert not str(result.get("reason") or "").startswith("verification_")


def test_c2_successful_verification_completes(
    db_session, tmp_path, monkeypatch, c2_env
):
    _gateway(monkeypatch, [_result("SUCCESS", 0, "1 passed")])
    ctx, _, runtime, debug_runtime, restores, _ = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )

    assert _run(ctx)["status"] == "completed"
    assert debug_runtime.prompts == [] and runtime.prompts == [] and restores == []


def test_executed_verification_failure_has_no_refusal(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)

    def executed(**kwargs):
        return {
            "success": False,
            "command": kwargs["command"],
            "returncode": 1,
            "output": FAILED_PYTEST,
            "verification_evidence": {
                "command_execution_status": "completed",
                "execution_kind": "subprocess",
                "process_exit_code": 1,
            },
        }

    monkeypatch.setattr(execution_flow, "execute_verification_command", executed)
    assessment = _assess(tmp_path, _ops_step(tmp_path, PYTEST))

    assert assessment.step_status == "failed"
    assert assessment.verification_refusal is None
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=PYTEST,
        stderr=assessment.error_message,
        verification_refusal=assessment.verification_refusal,
    )
    assert envelope.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES
