"""P47-CORE-22: pre-mutation baseline verification admission and attribution.

EVAL-18 produced an independently correct candidate, but its model-selected
``python -m pytest -q test_six.py`` could not collect on the baseline, and the
Engine learned that only after mutation.  The accepted Plan's admitted pytest
commands now run once on the unchanged baseline through the existing C2
Gateway, before Accepted Plan persistence; only a demonstrated, correctable
outcome enters the existing Planning Repair funnel.

Provider seams and the Host Sandbox are replaced: no provider is called, no
Sandbox is reached and no generated code runs.  The retained EVAL-18 Plan and
C2 output are vendored (sha-pinned) in ``fixtures/``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.models import TaskExecution, TaskStatus
from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.execution.runtime import pre_run_baseline
from app.services.orchestration.phases import planning_verification as pv
from app.services.orchestration.phases.planning_flow import execute_planning_phase
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
    accepted_plan_identity,
)
from app.services.orchestration.validation.parsing import extract_structured_text
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.planner_timeout_test_helpers import (
    _patch_planning_flow_external_writes,
)

FIXTURE = (
    Path(__file__).parent / "fixtures/p47_core22_eval18_baseline_verification.json"
)
FIXTURE_SHA256 = "c880f5e076e994659f19e054dc56262a2fee1a5421e4f5dbf272b664f691e4b9"
RETAINED = json.loads(FIXTURE.read_text(encoding="utf-8"))
EVAL18_PLAN = RETAINED["accepted_plan"]
EVAL18_COMMAND = RETAINED["verification"]["declared_command"]
EVAL18_OUTPUT = RETAINED["verification"]["bounded_output"]
TASK = (
    "A compatibility user reports that a nested class decorated with "
    "six.add_metaclass loses its qualified name. Reproduce the symptom and "
    "correct the compatibility implementation while preserving normal metaclass "
    "behavior. Verify the focused regression through the contained acceptance route."
)
FOCUSED = "test_qualname_regression.py"
FOCUSED_COMMAND = f"python -m pytest -q {FOCUSED}"


def _corrected_plan() -> list[dict]:
    """Scripted correction (not a model output): same edit, usable command."""

    plan = json.loads(json.dumps(EVAL18_PLAN))
    plan[1]["commands"] = [FOCUSED_COMMAND]
    plan[1]["verification"] = FOCUSED_COMMAND
    return plan


def _workspace(root: Path) -> Path:
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    (root / "six.py").write_text(
        '"""Minimal six baseline (retained add_metaclass block)."""\n\n'
        + RETAINED["six_py_region"],
        encoding="utf-8",
    )
    (root / "test_six.py").write_text(RETAINED["test_six_head"], encoding="utf-8")
    (root / FOCUSED).write_text(
        "import six\n\n\ndef test_nested_qualname():\n"
        "    class Outer:\n"
        "        @six.add_metaclass(type)\n"
        "        class Inner:\n"
        "            pass\n"
        "    assert Outer.Inner.__qualname__ == 'test_nested_qualname.<locals>"
        ".Outer.Inner'\n",
        encoding="utf-8",
    )
    return root


def _digest(root: Path) -> str:
    entries = sorted(
        (str(p.relative_to(root)), p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    )
    return hashlib.sha256(repr(entries).encode()).hexdigest()


class _Gateway:
    """Records contained runs; answers from a command → (rc, output) table."""

    def __init__(self, answers: dict[str, object]):
        self.answers = answers
        self.calls: list[dict] = []

    def __call__(self, *, project_dir, command, timeout_seconds):
        context = sandbox_gateway.current_sandbox_execution_context()
        self.calls.append(
            {
                "command": command,
                "project_dir": Path(project_dir),
                "timeout": timeout_seconds,
                "context": context,
            }
        )
        answer = self.answers[command]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def c2_route(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    monkeypatch.setattr(pv, "_original_project_dir", lambda ctx, root: root)


def _install_gateway(monkeypatch, answers) -> _Gateway:
    gateway = _Gateway(answers)
    monkeypatch.setattr(
        sandbox_gateway, "execute_candidate_command_in_sandbox", gateway
    )
    return gateway


def _admission_ctx(root: Path, task_execution_id: int | None = 452):
    return SimpleNamespace(
        db=MagicMock(),
        session=SimpleNamespace(instance_id="instance-305"),
        session_id=305,
        task_id=356,
        task_execution_id=task_execution_id,
        orchestration_state=SimpleNamespace(project_dir=root),
    )


# --- Fixture provenance ------------------------------------------------------


def test_vendored_eval18_fixture_is_pinned():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert RETAINED["verification"]["process_exit_code"] == 2
    assert EVAL18_COMMAND == "python -m pytest -q test_six.py"
    assert accepted_plan_identity(EVAL18_PLAN) == (
        "e06ed5f162b6aeca4354828fb6d0af91d07a5858db4e6e37da18f050dd7ac60c"
    )


# --- Attribution -------------------------------------------------------------


@pytest.mark.parametrize(
    "rc, output, planned, expected",
    [
        (0, "1 passed", set(), ("passed", "exit_0")),
        (1, "1 failed", set(), ("tests_failed", "exit_1")),
        (2, EVAL18_OUTPUT, {"six.py"}, ("unusable", "collection_error")),
        (
            2,
            EVAL18_OUTPUT,
            {"six.py", "test_six.py"},
            ("deferred_until_mutation", "collection_error_in_planned_file"),
        ),
        (
            2,
            "Interrupted: KeyboardInterrupt",
            set(),
            ("indeterminate", "exit_2_without_collection_error"),
        ),
        (
            4,
            "ERROR: file or directory not found: tests/test_x.py",
            set(),
            ("unusable", "target_not_found"),
        ),
        (
            4,
            "ERROR: file or directory not found: tests/test_x.py",
            {"tests/test_x.py"},
            ("deferred_until_mutation", "target_planned"),
        ),
        (
            4,
            "ImportError while loading conftest",
            set(),
            ("indeterminate", "exit_4_without_missing_target"),
        ),
        (5, "no tests ran in 0.01s", set(), ("unusable", "no_tests_collected")),
        (
            5,
            "no tests ran in 0.01s",
            {"tests/test_new.py"},
            ("deferred_until_mutation", "tests_planned"),
        ),
        (5, "", set(), ("indeterminate", "exit_5_without_empty_run")),
        (3, "INTERNALERROR", set(), ("indeterminate", "exit_3")),
        (None, "", set(), ("infrastructure_unavailable", "timeout")),
    ],
)
def test_baseline_outcomes_need_output_evidence_not_exit_codes(
    rc, output, planned, expected
):
    assert (
        pv.classify_baseline_pytest_result(
            return_code=rc, output=output, pytest_args=("-q",), planned=planned
        )
        == expected
    )


# --- A/B/C/L: the canonical Planning seam ------------------------------------


class _Calls:
    def __init__(self):
        self.discovery = 0
        self.planning = 0
        self.repair_prompts: list[str] = []


def _run_planning(
    tmp_path, monkeypatch, *, initial, repaired, answers, root_setup=None
):
    _patch_planning_flow_external_writes(monkeypatch)
    # Pin the runtime's declared repair context (32768) so the repair prompt
    # route does not depend on whether a local .env is loaded (CI has none
    # and would otherwise fall back to the compact 8000-char prompt).
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._build_reasoning_artifact",
        lambda *args, **kwargs: {
            "intent": "Preserve nested qualified names",
            "workspace_facts": [],
            "planned_actions": [],
            "verification_plan": ["Run the focused regression"],
        },
    )
    monkeypatch.setattr(
        ValidatorService,
        "validate_reasoning_artifact",
        staticmethod(
            lambda *args, **kwargs: SimpleNamespace(
                accepted=True, status="accepted", reasons=[]
            )
        ),
    )
    recorded: list = []
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.record_validation_verdict",
        lambda db, session_id, task_id, state, verdict, **kw: (
            recorded.append(verdict)
            if getattr(verdict, "stage", None) == "plan"
            else None
        ),
    )
    calls = _Calls()

    async def planning_lock(cls, runtime_service, prompt, **kwargs):
        if kwargs.get("diagnostic_label") == "PLANNING_DISCOVERY":
            calls.discovery += 1
            return {
                "status": "completed",
                "output": json.dumps({"action": "read_file", "path": "six.py"}),
            }
        calls.planning += 1
        return {"status": "completed", "output": json.dumps(initial)}

    async def fake_repair(runtime_service, repair_prompt, repair_timeout, **kwargs):
        calls.repair_prompts.append(repair_prompt)
        return {"status": "completed", "output": json.dumps(repaired)}

    monkeypatch.setattr(
        PlannerService, "_execute_task_with_planning_lock", classmethod(planning_lock)
    )
    monkeypatch.setattr(
        PlannerService, "_invoke_repair_prompt", staticmethod(fake_repair)
    )
    gateway = _install_gateway(monkeypatch, answers)
    root = _workspace(tmp_path / "six")
    if root_setup is not None:
        root_setup(root)
    before = _digest(root)
    state = MagicMock()
    state.project_dir = root
    state.project_context = ""
    state.plan = []
    state.current_step_index = 0
    state.reasoning_artifact = None

    class Runtime:
        def get_backend_metadata(self):
            return {}

    task = MagicMock()
    task.title = "Nested class qualified name preservation"
    task.description = TASK
    task.plan_position = 1
    task.steps = None
    ctx = OrchestrationRunContext(
        db=MagicMock(),
        session=SimpleNamespace(instance_id="instance-305"),
        project=MagicMock(),
        task=task,
        session_task_link=MagicMock(),
        session_id=305,
        task_id=356,
        prompt=TASK,
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="standard",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=Runtime(),
        task_service=MagicMock(),
        logger=logging.getLogger("test.core22"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=MagicMock(),
        task_execution_id=452,
    )
    ctx.error_handler.attempt_json_parsing = lambda output, **kwargs: (
        True,
        json.loads(output),
        "json",
    )
    result = execute_planning_phase(
        ctx=ctx,
        workspace_review={"has_existing_files": True},
        extract_structured_text=extract_structured_text,
        extract_plan_steps=lambda value: value if isinstance(value, list) else None,
        looks_like_truncated_multistep_plan=lambda text, plan: False,
        normalize_plan_with_live_logging=lambda *args, **kwargs: args[3],
        workspace_violation_error_cls=RuntimeError,
    )
    assert _digest(root) == before, "baseline admission must not mutate"
    return SimpleNamespace(
        result=result,
        ctx=ctx,
        calls=calls,
        gateway=gateway,
        recorded=recorded,
        root=root,
    )


def test_a_eval18_unusable_command_found_before_mutation_and_repair_exhausts(
    tmp_path, monkeypatch, c2_route
):
    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=EVAL18_PLAN,
        repaired=EVAL18_PLAN,  # the model repeats the unusable command
        answers={EVAL18_COMMAND: (2, EVAL18_OUTPUT)},
    )

    # Identified before mutation, through the trusted contained route.
    assert [call["command"] for call in run.gateway.calls] == [EVAL18_COMMAND]
    context = run.gateway.calls[0]["context"]
    assert (context.task_execution_id, context.session_id, context.task_id) == (
        452,
        305,
        356,
    )
    assert context.session_instance_id == "instance-305"
    # The existing funnel: one Planning Repair carried the truthful finding.
    assert run.calls.discovery == 1 and run.calls.planning == 1
    assert len(run.calls.repair_prompts) == 1
    assert "verification_unusable_on_baseline" in run.calls.repair_prompts[0]
    assert "module 'py' has no attribute 'test'" in run.calls.repair_prompts[0]
    # Unchanged command on unchanged baseline: no second contained run.
    assert len(run.gateway.calls) == 1
    # No authority for the unresolved Plan; truthful terminal before mutation.
    assert run.recorded and all(not v.accepted for v in run.recorded)
    assert all(accepted_path_authority_from_verdict(v) is None for v in run.recorded)
    assert run.result == {
        "status": "failed",
        "reason": "planning_validation_failed_after_repair",
    }
    assert "verification_unusable_on_baseline" in str(
        run.ctx.orchestration_state.abort_reason
    )
    assert run.ctx.task.steps is None


def test_b_scripted_correction_revalidates_with_its_own_identity_and_apa(
    tmp_path, monkeypatch, c2_route
):
    corrected = _corrected_plan()
    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=EVAL18_PLAN,
        repaired=corrected,
        answers={
            EVAL18_COMMAND: (2, EVAL18_OUTPUT),
            # The focused regression fails before the fix: a legitimate bug fix.
            FOCUSED_COMMAND: (1, "1 failed in 0.02s"),
        },
    )

    assert run.result == {"status": "completed"}
    assert [c["command"] for c in run.gateway.calls] == [
        EVAL18_COMMAND,
        FOCUSED_COMMAND,
    ]
    assert len(run.calls.repair_prompts) == 1
    final = run.recorded[-1]
    assert final.accepted
    authority = accepted_path_authority_from_verdict(final)
    persisted = json.loads(run.ctx.task.steps)
    # The final APA binds the persisted (repaired, revalidated) Plan only.
    assert authority.accepted_plan_identity == accepted_plan_identity(persisted)
    assert authority.accepted_plan_identity != accepted_plan_identity(EVAL18_PLAN)
    assert persisted[1]["verification"] == FOCUSED_COMMAND
    assert persisted[0]["ops"] == corrected[0]["ops"]
    assert [g.path.value for g in authority.grants] == ["six.py"]
    admission = final.details["baseline_verification_admission"]
    assert admission["commands"][0]["outcome"] == "tests_failed"
    assert admission["unusable"] == []


def test_c_l_baseline_pass_keeps_the_two_request_fast_path(
    tmp_path, monkeypatch, c2_route
):
    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=_corrected_plan(),
        repaired=[],
        answers={FOCUSED_COMMAND: (0, "1 passed in 0.01s")},
    )

    assert run.result == {"status": "completed"}
    assert (run.calls.discovery, run.calls.planning) == (1, 1)
    assert run.calls.repair_prompts == []
    assert len(run.gateway.calls) == 1
    assert len(run.recorded) == 1 and run.recorded[0].accepted
    assert accepted_path_authority_from_verdict(run.recorded[0]) is not None


def test_l_without_the_contained_route_nothing_runs_and_validation_is_unchanged(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    gateway = _install_gateway(monkeypatch, {})
    root = _workspace(tmp_path / "six")
    record = pv.admit_baseline_verification(
        _admission_ctx(root), EVAL18_PLAN, results_cache={}
    )
    assert record["reason"] == "contained_route_unavailable"
    assert gateway.calls == []


# --- D/E/F: legitimate verification deferred until mutation ------------------


def _plan_with(verification: str, ops: list[dict], expected=None) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "change",
            "commands": [],
            "verification": None,
            "expected_files": expected or [op["path"] for op in ops],
            "ops": ops,
        },
        {
            "step_number": 2,
            "description": "verify",
            "commands": [verification],
            "verification": verification,
            "expected_files": [],
            "ops": [],
        },
    ]


@pytest.mark.parametrize(
    "verification, ops, cause",
    [
        (
            "python -m pytest -q tests/test_new_feature.py",
            [{"op": "write_file", "path": "tests/test_new_feature.py", "content": "x"}],
            "target_planned",
        ),
        (
            "python -m pytest -q test_six.py",
            [{"op": "write_file", "path": "conftest.py", "content": "x"}],
            "planned_configuration",
        ),
        (
            "python -m pytest -q test_six.py",
            [{"op": "append_file", "path": "requirements-dev.txt", "content": "x"}],
            "planned_configuration",
        ),
    ],
)
def test_e_f_planned_file_symbol_or_configuration_defers_without_a_run(
    tmp_path, monkeypatch, c2_route, verification, ops, cause
):
    gateway = _install_gateway(monkeypatch, {})
    root = _workspace(tmp_path / "six")
    record = pv.admit_baseline_verification(
        _admission_ctx(root), _plan_with(verification, ops), results_cache={}
    )
    assert record["status"] == "checked"
    assert [c["outcome"] for c in record["commands"]] == ["deferred_until_mutation"]
    assert record["commands"][0]["cause"] == cause
    assert record["unusable"] == [] and gateway.calls == []


def test_existing_planned_target_records_environment_unknown_without_repairing(
    tmp_path, monkeypatch, c2_route
):
    """An existing planned test target can reveal an image limitation safely."""

    command = "python -m pytest -q tests"
    gateway = _install_gateway(
        monkeypatch,
        {
            command: (
                2,
                "ERROR collecting tests/test_other.py\n"
                "tests/test_other.py:1: in <module>\n"
                "E   ModuleNotFoundError: No module named 'whatever'\n"
                "1 error in 0.01s",
            )
        },
    )
    root = _workspace(tmp_path / "six")
    (root / "tests").mkdir()
    (root / "tests/test_existing.py").write_text("def test_existing(): pass\n")
    (root / "tests/test_other.py").write_text("import whatever\n")
    plan = _plan_with(
        command,
        [
            {
                "op": "append_file",
                "path": "tests/test_existing.py",
                "content": "\n",
            }
        ],
    )

    record = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache={}
    )

    assert len(gateway.calls) == 1
    entry = record["commands"][0]
    assert (entry["outcome"], entry["cause"]) == (
        "deferred_until_mutation",
        "environment_compatibility_unknown",
    )
    assert entry["environment_probe"] is True
    assert entry["pre_mutation_outcome"] == "unusable"
    assert entry["environment_compatibility"] == "unknown"
    assert record["unusable"] == []


def test_existing_target_environment_probe_does_not_consume_planning_repair(
    tmp_path, monkeypatch, c2_route
):
    command = "python -m pytest -q tests"
    plan = json.loads(json.dumps(EVAL18_PLAN))
    plan[1]["commands"] = [command]
    plan[1]["verification"] = command
    plan[0]["ops"].append(
        {"op": "append_file", "path": "tests/test_existing.py", "content": "\n"}
    )
    plan[0]["expected_files"].append("tests/test_existing.py")

    def prepare_root(root):
        (root / "tests").mkdir()
        (root / "tests/test_existing.py").write_text(
            "def test_existing(): pass\n", encoding="utf-8"
        )
        (root / "tests/test_other.py").write_text("import whatever\n", encoding="utf-8")

    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=plan,
        repaired=[],
        answers={
            command: (
                2,
                "ERROR collecting tests/test_other.py\n"
                "tests/test_other.py:1: in <module>\n"
                "E   ModuleNotFoundError: No module named 'whatever'\n",
            )
        },
        root_setup=prepare_root,
    )

    assert run.result == {"status": "completed"}
    assert run.calls.repair_prompts == []
    assert run.recorded and run.recorded[-1].accepted
    admission = run.recorded[-1].details["baseline_verification_admission"]
    entry = admission["commands"][0]
    assert entry["environment_compatibility"] == "unknown"
    assert entry["pre_mutation_cause"] == "sandbox_module_unavailable"
    assert admission["unusable"] == []


def test_existing_planned_target_defers_behavior_after_environment_probe(
    tmp_path, monkeypatch, c2_route
):
    command = "python -m pytest -q test_six.py"
    gateway = _install_gateway(monkeypatch, {command: (1, "1 failed")})
    root = _workspace(tmp_path / "six")
    plan = _plan_with(
        command,
        [{"op": "append_file", "path": "test_six.py", "content": "\n"}],
    )

    record = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache={}
    )

    assert len(gateway.calls) == 1
    entry = record["commands"][0]
    assert (entry["outcome"], entry["cause"]) == (
        "deferred_until_mutation",
        "target_planned",
    )
    assert entry["environment_probe"] is True
    assert entry["pre_mutation_outcome"] == "tests_failed"
    assert entry["environment_compatibility"] == "supported"
    assert record["unusable"] == []


def test_d_baseline_test_failure_is_recorded_and_admissible(
    tmp_path, monkeypatch, c2_route
):
    gateway = _install_gateway(monkeypatch, {FOCUSED_COMMAND: (1, "1 failed")})
    root = _workspace(tmp_path / "six")
    record = pv.admit_baseline_verification(
        _admission_ctx(root), _corrected_plan(), results_cache={}
    )
    assert record["commands"][0]["outcome"] == "tests_failed"
    assert record["unusable"] == [] and len(gateway.calls) == 1


# --- G/H: infrastructure and refusal ------------------------------------------


@pytest.mark.parametrize(
    "error, outcome",
    [
        (
            OSError("sandbox_gateway_refused:host_unavailable"),
            "infrastructure_unavailable",
        ),
        (
            OSError("sandbox_gateway_refused:sandbox_bridge_unconfigured"),
            "infrastructure_unavailable",
        ),
        (OSError("sandbox_gateway_refused:host_rejected:policy"), "refused"),
        (OSError("sandbox_gateway_refused:dispatch_not_claimed"), "refused"),
        (sandbox_gateway.SandboxLateResult("late_result:task_not_running"), "refused"),
        ((None, ""), "infrastructure_unavailable"),
    ],
)
def test_g_h_infrastructure_or_refusal_never_becomes_a_repair_finding(
    tmp_path, monkeypatch, c2_route, error, outcome
):
    plan = _corrected_plan()
    plan.append(
        dict(
            plan[1],
            step_number=3,
            commands=[EVAL18_COMMAND],
            verification=EVAL18_COMMAND,
        )
    )
    gateway = _install_gateway(monkeypatch, {FOCUSED_COMMAND: error})

    def no_local_process(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("local process fallback")

    monkeypatch.setattr("subprocess.run", no_local_process)
    monkeypatch.setattr("subprocess.Popen", no_local_process)
    root = _workspace(tmp_path / "six")
    record = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache={}
    )
    assert record["commands"][0]["outcome"] == outcome
    # The same Gateway answer covers the next command: one execution only.
    assert record["commands"][1]["outcome"] == "not_checked"
    assert record["unusable"] == [] and len(gateway.calls) == 1


def test_h_snapshot_refusal_is_recorded_without_a_gateway_call(
    tmp_path, monkeypatch, c2_route
):
    gateway = _install_gateway(monkeypatch, {})
    root = _workspace(tmp_path / "six")
    (root / "link.py").symlink_to(tmp_path / "outside.py")
    record = pv.admit_baseline_verification(
        _admission_ctx(root), EVAL18_PLAN, results_cache={}
    )
    assert record == {
        "status": "refused",
        "reason": "snapshot_refused:snapshot_symlink_rejected",
        "commands": [],
        "unusable": [],
        "gateway_executions": 0,
    }
    assert gateway.calls == []


# --- I: bounded reuse without stale evidence ----------------------------------


def test_i_duplicate_commands_run_once_and_reuse_never_crosses_a_change(
    tmp_path, monkeypatch, c2_route
):
    gateway = _install_gateway(monkeypatch, {EVAL18_COMMAND: (2, EVAL18_OUTPUT)})
    root = _workspace(tmp_path / "six")
    plan = json.loads(json.dumps(EVAL18_PLAN))
    plan[0]["verification"] = EVAL18_COMMAND  # same command in two steps
    cache: dict = {}

    first = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache=cache
    )
    assert first["commands"][0]["step_numbers"] == [1, 2]
    assert len(gateway.calls) == 1

    again = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache=cache
    )
    assert again["commands"][0]["reused"] is True
    assert again["gateway_executions"] == 0 and len(gateway.calls) == 1

    (root / "six.py").write_text("changed = True\n", encoding="utf-8")
    changed = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache=cache
    )
    assert changed["commands"][0]["reused"] is False
    assert changed["snapshot_sha256"] != first["snapshot_sha256"]
    assert len(gateway.calls) == 2


def test_i_reuse_reclassifies_the_observed_result_for_the_current_plan(
    tmp_path, monkeypatch, c2_route
):
    """P48-ARCH-05-R1: the cache holds the observed run, not a verdict.

    The classification depends on the Plan's planned paths, which are not in
    the cache key; a repaired Plan that adds the missing tests must not be
    refused again with the previous Plan's verdict.
    """

    command = "python -m pytest -q"
    gateway = _install_gateway(monkeypatch, {command: (5, "no tests ran in 0.01s")})
    root = _workspace(tmp_path / "six")
    cache: dict = {}
    source_only = _plan_with(
        command, [{"op": "append_file", "path": "six.py", "content": "x"}]
    )
    first = pv.admit_baseline_verification(
        _admission_ctx(root), source_only, results_cache=cache
    )
    assert first["commands"][0]["cause"] == "no_tests_collected"
    assert first["unusable"]

    with_tests = _plan_with(
        command,
        [
            {"op": "append_file", "path": "six.py", "content": "x"},
            {"op": "write_file", "path": "tests/test_feature.py", "content": "x"},
        ],
    )
    repaired = pv.admit_baseline_verification(
        _admission_ctx(root), with_tests, results_cache=cache
    )
    entry = repaired["commands"][0]
    assert entry["reused"] is True and len(gateway.calls) == 1
    assert (entry["outcome"], entry["cause"]) == (
        "deferred_until_mutation",
        "tests_planned",
    )
    assert repaired["unusable"] == []

    # And back: the same observation still refuses a Plan without tests.
    again = pv.admit_baseline_verification(
        _admission_ctx(root), source_only, results_cache=cache
    )
    assert again["commands"][0]["cause"] == "no_tests_collected"
    assert len(gateway.calls) == 1


def test_i_baseline_command_bound(tmp_path, monkeypatch, c2_route):
    commands = [f"python -m pytest -q test_{i}.py" for i in range(5)]
    gateway = _install_gateway(monkeypatch, {c: (0, "1 passed") for c in commands})
    root = _workspace(tmp_path / "six")
    plan = [
        {"step_number": i + 1, "commands": [c], "verification": c, "ops": []}
        for i, c in enumerate(commands)
    ]
    record = pv.admit_baseline_verification(
        _admission_ctx(root), plan, results_cache={}
    )
    assert len(gateway.calls) == pv.MAX_BASELINE_VERIFICATION_COMMANDS == 3
    assert [c["cause"] for c in record["commands"][3:]] == [
        "baseline_command_bound"
    ] * 2


# --- J: containment of baseline side effects ----------------------------------


def test_j_real_gateway_sends_a_snapshot_copy_and_side_effects_cannot_return(
    tmp_path, monkeypatch
):
    root = _workspace(tmp_path / "six")
    before = _digest(root)

    class SideEffectClient:
        """A Sandbox stand-in whose 'pytest' deletes and writes in its copy."""

        def __init__(self):
            self.copy_root = tmp_path / "sandbox-copy"

        def launcher_epoch(self):
            return 1

        def execute(self, request):
            for entry in request.workspace_snapshot:
                target = self.copy_root / entry["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(base64.b64decode(entry["content"]))
            (self.copy_root / "six.py").unlink()
            (self.copy_root / ".pytest_cache").mkdir()
            (self.copy_root / "side_effect.txt").write_text("written by tests")
            return SimpleNamespace(
                execution_status="SUCCESS",
                exit_code=0,
                stdout="1 passed",
                stderr="",
                error_code=None,
            )

    authority = {
        "task_execution_id": 452,
        "session_id": 305,
        "session_instance_id": "instance-305",
        "task_id": 356,
        "attempt_number": 1,
        "worker_identity": "host:1:start",
        "dispatch_fence": 1,
        "dispatch_celery_task_id": "celery",
    }
    monkeypatch.setattr(
        sandbox_gateway, "resolve_attempt_authority", lambda c: authority
    )
    client = SideEffectClient()
    context = sandbox_gateway.SandboxExecutionContext(
        db=MagicMock(),
        task_execution_id=452,
        session_id=305,
        task_id=356,
        session_instance_id="instance-305",
    )
    outcome = sandbox_gateway.SandboxExecutionGateway(client).execute_pytest(
        context, ["-q", FOCUSED], root, 10
    )
    assert outcome.accepted and outcome.result.exit_code == 0
    assert not (client.copy_root / "six.py").exists()
    assert _digest(root) == before
    assert not (root / "side_effect.txt").exists()


# --- K: recovery and resume ----------------------------------------------------


def test_k_reused_attempt_is_never_presented_as_baseline(
    tmp_path, monkeypatch, db_session
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    gateway = _install_gateway(monkeypatch, {EVAL18_COMMAND: (2, EVAL18_OUTPUT)})
    root = _workspace(tmp_path / "six")

    first = TaskExecution(
        session_id=305, task_id=356, attempt_number=1, status=TaskStatus.RUNNING
    )
    db_session.add(first)
    db_session.commit()
    ctx = _admission_ctx(root, task_execution_id=first.id)
    ctx.db = db_session
    assert pv._original_project_dir(ctx, root) == root

    resumed = TaskExecution(
        session_id=305, task_id=356, attempt_number=2, status=TaskStatus.RUNNING
    )
    db_session.add(resumed)
    db_session.commit()
    (root / "six.py").write_text("partially applied candidate\n", encoding="utf-8")
    ctx = _admission_ctx(root, task_execution_id=resumed.id)
    ctx.db = db_session
    record = pv.admit_baseline_verification(ctx, EVAL18_PLAN, results_cache={})
    assert record["reason"] == "workspace_baseline_unproven"
    assert record["unusable"] == [] and gateway.calls == []

    # P51-LIFECYCLE-52: the retry's own pre-run snapshot is the original project.
    snapshot = Path(pre_run_baseline(root, 356, resumed.id)["snapshot_path"])
    snapshot.mkdir(parents=True)
    (snapshot / "six.py").write_text("original\n", encoding="utf-8")
    (snapshot / "test_six.py").write_text("import six\n", encoding="utf-8")
    record = pv.admit_baseline_verification(ctx, EVAL18_PLAN, results_cache={})
    assert record["status"] == "checked"
    assert record["task_execution_id"] == resumed.id
    assert [call["project_dir"] for call in gateway.calls] == [snapshot.resolve()]
