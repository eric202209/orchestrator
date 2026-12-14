"""P49-CORE-04: canonical src-layout verification responsibility.

P49-VERIFY-03 showed that on the structured route the historical Phase 12K
Task-1 src-layout normalizer rewrote an accepted Plan's supported pytest
verification into an inline ``python -c`` script, which the revalidation then
rejected as ``unsupported_verification_command``: the Engine turned a valid
Plan into ``repair_required`` and handed its own correction to the model.

These fixtures drive the real ``execute_planning_phase`` with provider and
Gateway seams replaced (no provider, no Sandbox, no generated code) and pin
the execution topology explicitly, so the result does not depend on a local
``.env``.
"""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.phases import planning_flow, planning_task1_bootstrap
from app.services.orchestration.phases import planning_verification as pv
from app.services.orchestration.phases.planning_flow import execute_planning_phase
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
    accepted_plan_identity,
)
from app.services.orchestration.validation.parsing import extract_structured_text
from app.services.orchestration.validation.rules.core_execution_capability import (
    c2_sandbox_route_admits_verification,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.sandbox_bridge.docker_executor import PYTEST_BOOTSTRAP
from app.tests.planner_timeout_test_helpers import (
    _patch_planning_flow_external_writes,
)

PYTEST = "python -m pytest -q"
# The exact command the retired Phase 12K pass produced from ``PYTEST``.
RETIRED_REWRITE = (
    "python -c \"import sys,pytest; sys.path.insert(0, 'src'); "
    "raise SystemExit(pytest.main(['-q']))\""
)
SOURCE = "def greet(name: str) -> str:\n    return f'Hello, {name}!'\n"
TEST = (
    "from greeting.core import greet\n\n\n"
    "def test_greet():\n"
    "    assert greet('Ada') == 'Hello, Ada!'\n"
)


def _bootstrap_plan(verification: str = PYTEST, *, src_layout: bool = True):
    package = "src/greeting" if src_layout else "greeting"
    return [
        {
            "step_number": 1,
            "description": "Create the greeting package and its test",
            "commands": [verification],
            "verification": verification,
            "rollback": None,
            "expected_files": [
                f"{package}/__init__.py",
                f"{package}/core.py",
                "tests/test_core.py",
            ],
            "ops": [
                {"op": "write_file", "path": f"{package}/__init__.py", "content": ""},
                {"op": "write_file", "path": f"{package}/core.py", "content": SOURCE},
                {"op": "write_file", "path": "tests/test_core.py", "content": TEST},
            ],
        }
    ]


TASK = (
    "Create a greeting package with a greet(name) function returning "
    "'Hello, <name>!' and a pytest test for it."
)


class _Gateway:
    def __init__(self, answers: dict[str, object]):
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, *, project_dir, command, timeout_seconds):
        self.calls.append(command)
        return self.answers[command]


@pytest.fixture
def c2_route(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    monkeypatch.setattr(pv, "_baseline_is_original_workspace", lambda ctx: True)


def _pin_topology(monkeypatch, topology: ExecutionTopology) -> None:
    monkeypatch.setattr(
        "app.services.agents.agent_runtime.resolve_execution_topology_for_role",
        lambda db, role=None: topology,
    )


def _run_planning(
    tmp_path,
    monkeypatch,
    *,
    initial,
    repaired=None,
    topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    answers=None,
    plan_position=1,
):
    _patch_planning_flow_external_writes(monkeypatch)
    _pin_topology(monkeypatch, topology)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._build_reasoning_artifact",
        lambda *args, **kwargs: {
            "intent": "Create the greeting package",
            "workspace_facts": [],
            "planned_actions": [],
            "verification_plan": ["Run the package tests"],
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
    validations: list = []
    real_validate_plan = ValidatorService.validate_plan

    def spy_validate_plan(*args, **kwargs):
        outcome = real_validate_plan(*args, **kwargs)
        validations.append(outcome)
        return outcome

    monkeypatch.setattr(ValidatorService, "validate_plan", spy_validate_plan)
    admissions: list = []
    real_admission = planning_flow.admit_baseline_verification

    def spy_admission(ctx, plan, **kwargs):
        admissions.append(json.loads(json.dumps(plan)))
        return real_admission(ctx, plan, **kwargs)

    monkeypatch.setattr(planning_flow, "admit_baseline_verification", spy_admission)
    normalizations: list[str] = []
    monkeypatch.setattr(
        planning_task1_bootstrap,
        "emit_phase_event",
        lambda *args, **kwargs: normalizations.append(
            (kwargs.get("details") or {}).get("reason")
        ),
    )
    calls = SimpleNamespace(planning=0, repair_prompts=[])

    async def planning_lock(cls, runtime_service, prompt, **kwargs):
        if kwargs.get("diagnostic_label") == "PLANNING_DISCOVERY":
            return {"status": "completed", "output": json.dumps({"action": "stop"})}
        calls.planning += 1
        return {"status": "completed", "output": json.dumps(initial)}

    async def fake_repair(runtime_service, repair_prompt, repair_timeout, **kwargs):
        calls.repair_prompts.append(repair_prompt)
        return {"status": "completed", "output": json.dumps(repaired or initial)}

    monkeypatch.setattr(
        PlannerService, "_execute_task_with_planning_lock", classmethod(planning_lock)
    )
    monkeypatch.setattr(
        PlannerService, "_invoke_repair_prompt", staticmethod(fake_repair)
    )
    gateway = _Gateway(answers or {})
    monkeypatch.setattr(
        sandbox_gateway, "execute_candidate_command_in_sandbox", gateway
    )
    root = (tmp_path / "greeting").resolve()
    root.mkdir(parents=True)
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
    task.title = "Greeting package"
    task.description = TASK
    task.plan_position = plan_position
    task.steps = None
    ctx = OrchestrationRunContext(
        db=MagicMock(),
        session=SimpleNamespace(instance_id="instance-49"),
        project=MagicMock(),
        task=task,
        session_task_link=MagicMock(),
        session_id=49,
        task_id=4,
        prompt=TASK,
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="standard",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=Runtime(),
        task_service=MagicMock(),
        logger=logging.getLogger("test.p49_core04"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=MagicMock(),
        task_execution_id=490,
    )
    ctx.error_handler.attempt_json_parsing = lambda output, **kwargs: (
        True,
        json.loads(output),
        "json",
    )
    result = execute_planning_phase(
        ctx=ctx,
        workspace_review={"has_existing_files": False},
        extract_structured_text=extract_structured_text,
        extract_plan_steps=lambda value: value if isinstance(value, list) else None,
        looks_like_truncated_multistep_plan=lambda text, plan: False,
        normalize_plan_with_live_logging=lambda *args, **kwargs: args[3],
        workspace_violation_error_cls=RuntimeError,
    )
    persisted = json.loads(task.steps) if isinstance(task.steps, str) else None
    return SimpleNamespace(
        result=result,
        ctx=ctx,
        calls=calls,
        gateway=gateway,
        recorded=recorded,
        normalizations=normalizations,
        validations=validations,
        admissions=admissions,
        persisted=persisted,
        root=root,
    )


# --- B1: accepted structured-route src-layout Plan ---------------------------


def test_b1_structured_accepted_src_layout_plan_stays_accepted(
    tmp_path, monkeypatch, c2_route
):
    plan = _bootstrap_plan()
    run = _run_planning(tmp_path, monkeypatch, initial=plan)

    # The Task-1 bootstrap contract applies (src-layout package markers).
    contract = run.validations[0].verdict.details["task1_bootstrap_contract"]
    assert contract["passed"]
    assert contract["python_package_markers"] == ["src/greeting/__init__.py"]
    # Initial validation accepted; the Engine no longer rewrites it.
    assert run.validations[0].accepted
    assert "task1_bootstrap_src_layout_normalized" not in run.normalizations
    assert run.result == {"status": "completed"}
    # No model request was spent repairing an Engine-induced transformation.
    assert run.calls.planning == 1 and run.calls.repair_prompts == []
    # The supported verification intent and the model-authored Plan survive.
    assert run.persisted == plan
    assert "pytest.ini" not in run.persisted[0]["expected_files"]
    # Final verdict and APA bind the actual accepted (persisted) Plan.
    final = run.recorded[-1]
    assert final.accepted
    authority = accepted_path_authority_from_verdict(final)
    assert authority.accepted_plan_identity == accepted_plan_identity(run.persisted)
    assert authority.accepted_plan_identity == accepted_plan_identity(plan)
    # Baseline verification admission still runs on that same Plan.
    assert run.admissions == [plan]


# --- B2: rejected structured-route Plan reaching the same seam ---------------


def test_b2_rejected_plan_repair_sees_only_the_models_own_defect(
    tmp_path, monkeypatch, c2_route
):
    """A rejected first-ordered Plan used to be rewritten too.

    Restricting the retired pass to accepted Plans would have left the
    rewrite reachable here: the repair prompt would carry an Engine-made
    ``python -c`` command the model never wrote.
    """

    def two_step(command: str) -> list[dict]:
        plan = _bootstrap_plan()
        plan.append(
            {
                "step_number": 2,
                "description": "Run the package tests",
                "commands": [command],
                "verification": command,
                "rollback": None,
                "expected_files": [],
            }
        )
        return plan

    rejected = two_step("make test")
    repaired = two_step(PYTEST)
    run = _run_planning(tmp_path, monkeypatch, initial=rejected, repaired=repaired)

    first = run.validations[0]
    assert not first.accepted
    assert first.verdict.details["task1_bootstrap_contract"]["passed"]
    assert "task1_bootstrap_src_layout_normalized" not in run.normalizations
    # One legitimate Planning Repair, for the model's own command only.
    assert len(run.calls.repair_prompts) == 1
    prompt = run.calls.repair_prompts[0]
    assert "make test" in prompt
    assert "sys.path.insert" not in prompt
    assert run.result == {"status": "completed"}
    assert run.persisted == repaired
    authority = accepted_path_authority_from_verdict(run.recorded[-1])
    assert authority.accepted_plan_identity == accepted_plan_identity(repaired)


# --- B3: agent-runtime topology ----------------------------------------------


def test_b3_agent_runtime_keeps_the_contained_route_admitted_command(
    tmp_path, monkeypatch, c2_route
):
    """Under C2 every topology verifies through the Gateway, which admits the
    model's pytest command and refuses the retired inline rewrite."""

    plan = _bootstrap_plan()
    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=plan,
        topology=ExecutionTopology.AGENT_RUNTIME,
    )

    assert run.result == {"status": "completed"}
    assert "task1_bootstrap_src_layout_normalized" not in run.normalizations
    assert run.persisted == plan
    assert c2_sandbox_route_admits_verification(
        run.persisted[0]["verification"], run.root
    )
    authority = accepted_path_authority_from_verdict(run.recorded[-1])
    assert authority.accepted_plan_identity == accepted_plan_identity(plan)


def test_b3_retired_inline_rewrite_is_refused_by_the_gateway_on_any_topology(
    tmp_path, c2_route
):
    assert c2_sandbox_route_admits_verification(PYTEST, tmp_path)
    assert not c2_sandbox_route_admits_verification(RETIRED_REWRITE, tmp_path)


# --- B4: non-applicable cases -------------------------------------------------


@pytest.mark.parametrize(
    "case",
    ["flat_layout", "not_first_ordered"],
)
def test_b4_non_applicable_plans_are_persisted_as_written(
    tmp_path, monkeypatch, c2_route, case
):
    plan = {
        "flat_layout": lambda: _bootstrap_plan(src_layout=False),
        "not_first_ordered": _bootstrap_plan,
    }[case]()
    run = _run_planning(
        tmp_path,
        monkeypatch,
        initial=plan,
        plan_position=2 if case == "not_first_ordered" else 1,
    )

    assert run.result == {"status": "completed"}
    assert run.calls.repair_prompts == []
    assert run.persisted == plan
    authority = accepted_path_authority_from_verdict(run.recorded[-1])
    assert authority.accepted_plan_identity == accepted_plan_identity(plan)


# --- B5 / D: the canonical owner and the unchanged command surface -----------


def _snapshot(files: dict[str, str]) -> list[dict[str, object]]:
    return [
        {"path": path, "content": base64.b64encode(text.encode()).decode()}
        for path, text in sorted(files.items())
    ]


BOOTSTRAP_FILES = {
    "src/greeting/__init__.py": "",
    "src/greeting/core.py": SOURCE,
    "tests/test_core.py": TEST,
}


def test_b5_gateway_owns_the_src_layout_import_environment():
    # The accepted bootstrap Plan's tree gets the constant Gateway option,
    # which is also what makes the Launcher export the child PYTHONPATH.
    assert sandbox_gateway.src_layout_pytest_arguments(
        _snapshot(BOOTSTRAP_FILES), ["-q"]
    ) == ["--override-ini=pythonpath=src"]
    assert "spec['args'][:1]==['--override-ini=pythonpath=src']" in PYTEST_BOOTSTRAP
    assert "os.environ['PYTHONPATH']=os.path.abspath('src')" in PYTEST_BOOTSTRAP
    # The retired pass's injected pytest.ini suppressed that option, so child
    # interpreters lost the src import path on the contained route.
    injected = {**BOOTSTRAP_FILES, "pytest.ini": "[pytest]\npythonpath = src\n"}
    assert (
        sandbox_gateway.src_layout_pytest_arguments(_snapshot(injected), ["-q"]) == []
    )


def test_d_unsupported_verification_command_remains_rejected(
    tmp_path, monkeypatch, c2_route
):
    """The correction removes the Engine's rewrite; it does not admit it."""

    plan = _bootstrap_plan(RETIRED_REWRITE)
    run = _run_planning(tmp_path, monkeypatch, initial=plan)

    assert not run.validations[0].accepted
    assert any(
        "unsupported_verification_command" in reason
        for reason in run.validations[0].verdict.reasons
    )
    assert len(run.calls.repair_prompts) == 1
    assert run.result["status"] == "failed"
    assert all(not verdict.accepted for verdict in run.recorded)
