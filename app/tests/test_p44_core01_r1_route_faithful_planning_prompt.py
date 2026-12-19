"""P44-CORE-01-R1 R1-A: the rendered Planning prompts follow the active route.

CORE-01 made the C2 capability contract and Plan admission route-faithful. The
rest of the rendered Planning prompt still told the model to plan command-based
inspection (``rg --files``), shell work ("Shell is only for installs, builds,
tests, inspection"), and verifications the C2 route refuses (``npm run build``,
``py_compile``, non-literal ``sys.exit`` scripts). These tests render the
actual production prompts (full, minimal, ultra-minimal, Planning Repair and
compact Planning Repair) and check them against the admission predicates.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.agents.agent_backends import get_backend_descriptor
from app.services.orchestration.context.assembly import assemble_planning_prompt
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.prompt_contracts import (
    render_repair_verification_contract,
    render_verification_contract,
)
from app.services.orchestration.planning.repair_prompts import (
    _build_python_source_syntax_repair_guidance,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.validation.rules.core_execution_capability import (
    c2_sandbox_route_admits_step_commands,
    c2_sandbox_route_admits_verification,
)

TASK = "Fix page_numbers in pagekit/links.py so tests/test_links.py passes."
UNSUPPORTED_IN_C2 = (
    "rg --files",
    "Shell is only for installs, builds, tests, inspection",
    "Keep `commands` for shell tasks such as installs, builds, tests, inspection",
    "npm run build",
    "py_compile",
    "compile Python",
    "inspect -> edit -> verify",
    "start by inspecting",
    "inspect before editing",
    "inspect or extend them",
)


@pytest.fixture
def c2_mode(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "pagekit").mkdir(parents=True)
    (root / "pagekit" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pagekit" / "links.py").write_text(
        "def page_numbers(page):\n    return []\n", encoding="utf-8"
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_links.py").write_text(
        "from pagekit.links import page_numbers\n\n"
        "def test_x():\n    assert page_numbers(1) == []\n",
        encoding="utf-8",
    )
    return root


def _runtime():
    return SimpleNamespace(
        backend_descriptor=get_backend_descriptor("openai_chat_completions")
    )


def _render_all(root: Path) -> dict[str, str]:
    """Render each production Planning prompt the way its caller sends it."""

    runtime = _runtime()
    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        expected_paths=("pagekit/links.py",),
        workspace_identity=root,
    )
    state = SimpleNamespace(
        project_dir=str(root),
        project_workspace_path=str(root),
        project_context="",
        phase_history=[],
        validation_history=[],
        session_id=None,
        task_id=None,
        project_name="pagekit",
    )
    ctx = SimpleNamespace(
        orchestration_state=state,
        db=None,
        execution_profile="full_lifecycle",
        prompt=TASK,
        workflow_profile="default",
        planning_adaptation_profile="openclaw_default",
        planner_source_materialization=materialization,
        read_only_observation=None,
    )

    def with_contract(prompt: str) -> str:
        return PlannerService.include_execution_capability_contract(
            prompt, runtime_service=runtime, project_dir=root
        )

    # planning_flow: assemble -> profile -> contract.
    full = PlannerService.apply_prompt_profile(
        assemble_planning_prompt(
            ctx, {"has_existing_files": True, "file_count": 3, "source_file_count": 3}
        ),
        "local_qwen_json_array",
    )
    kwargs = {
        "project_dir": root,
        "prompt_profile": "local_qwen_json_array",
        "workspace_has_existing_files": True,
        "source_materialization": materialization,
    }
    invalid = json.dumps(
        [
            {
                "description": "List files",
                "commands": ["ls"],
                "verification": "pytest -q tests",
                "expected_files": [],
            }
        ]
    )
    reasons = ["unsupported_step_command in steps [1]"]
    repair = PlannerService.build_planning_repair_prompt_with_metadata(
        TASK,
        invalid,
        root,
        rejection_reasons=reasons,
        prompt_profile="local_qwen_json_array",
        workspace_has_existing_files=True,
    ).prompt
    compact = PlannerService.build_compact_planning_repair_prompt(
        invalid,
        rejection_reasons=reasons,
        prompt_profile="local_qwen_json_array",
        task_description=TASK,
        project_dir=root,
        source_materialization=materialization,
    )
    return {
        "full": with_contract(full),
        "minimal": with_contract(
            PlannerService.build_minimal_planning_prompt(TASK, **kwargs)
        ),
        "ultra": with_contract(
            PlannerService.build_ultra_minimal_planning_prompt(TASK, **kwargs)
        ),
        # _build_repair_prompt adds the contract for unsupported_step_command.
        "repair": with_contract(repair),
        "compact_repair": with_contract(compact),
    }


def _example_steps(prompt: str) -> list[dict]:
    """The example plan embedded after the 'Valid minimal JSON example' label."""

    match = re.search(
        r"Valid Minimal JSON Example:\**\n(\[.*?\n\])", prompt, flags=re.S | re.I
    )
    assert match, "example plan not found"
    return json.loads(match.group(1))


# --- C2 ---------------------------------------------------------------------------


def test_c2_prompts_carry_no_command_inspection_or_unsupported_guidance(
    c2_mode, workspace
):
    for name, prompt in _render_all(workspace).items():
        assert prompt.startswith("## EXECUTION CAPABILITY CONTRACT"), name
        for unavailable in UNSUPPORTED_IN_C2:
            assert unavailable not in prompt, (name, unavailable)


@pytest.mark.parametrize("name", ("full", "minimal", "ultra"))
def test_c2_example_plan_is_admitted_by_the_route(c2_mode, workspace, name):
    steps = _example_steps(_render_all(workspace)[name])

    assert steps
    for step in steps:
        commands = step.get("commands") or []
        verification = step.get("verification")
        if commands:
            assert c2_sandbox_route_admits_step_commands(
                commands, verification, workspace
            ), step
        if verification:
            assert c2_sandbox_route_admits_verification(verification, workspace), step


def test_c2_prompts_keep_source_understanding_and_supported_verification(
    c2_mode, workspace
):
    prompts = _render_all(workspace)

    for name, prompt in prompts.items():
        assert "Read source from the provided context" in prompt, name
        assert "pytest -q tests" in prompt, name
    for name in ("full", "minimal", "ultra"):
        assert "CURRENT SOURCE MATERIALIZATION" in prompts[name], name
        assert "provided source context" in prompts[name], name


@pytest.mark.parametrize("route", ("c2_mode", "local_mode"))
def test_planning_prompts_keep_the_verification_contract_qualifications(
    route, request, workspace
):
    request.getfixturevalue(route)
    contract = render_verification_contract()

    for qualification in (
        "`verification` alone does not make a step runnable",
        "A non-null value must be",
        "with a failure signal",
        "admitted by the resolved execution capability contract",
        "Prefer a safe focused check of requested Task behavior",
        "else appropriate existing regression tests",
        "model-declared checks are not independent acceptance",
    ):
        assert qualification in contract, qualification
    prompts = _render_all(workspace)
    for name, prompt in prompts.items():
        assert prompt.count(contract) == 1, name
    for name in ("full", "minimal", "ultra"):
        assert "one shell string or null" in prompts[name] or (
            "single shell string or null" in prompts[name]
        ), name


def test_c2_repair_guidance_does_not_reintroduce_refused_forms(c2_mode):
    syntax = _build_python_source_syntax_repair_guidance(
        ["python_source_syntax_invalid"]
    )

    assert syntax and "py_compile" not in syntax
    assert "pytest" in syntax


# --- Local mode (controls) --------------------------------------------------------


def test_local_prompts_keep_existing_inspection_and_shell_guidance(
    local_mode, workspace
):
    prompts = _render_all(workspace)

    assert "Local inspection forms admitted by this executor" in prompts["full"]
    assert (
        "Keep `commands` for shell tasks such as installs, builds, tests, "
        "inspection, and verification." in prompts["full"]
    )
    assert "Don't assume files exist; inspect before editing." in prompts["full"]
    assert "Prefer an inspect -> edit -> verify sequence" in prompts["minimal"]
    for name in ("minimal", "ultra", "repair", "compact_repair"):
        assert "Shell is only for installs, builds, tests, inspection" in (
            prompts[name]
        ), name
        assert "Tests: inspect tests; compile Python." in prompts[name], name
    for name in ("full", "minimal", "ultra"):
        commands = [c for s in _example_steps(prompts[name]) for c in s["commands"]]
        assert "rg --files . | sort" in commands, name
        assert "npm run build" in commands, name
    assert render_repair_verification_contract() in prompts["repair"]
    syntax = _build_python_source_syntax_repair_guidance(
        ["python_source_syntax_invalid"]
    )
    assert "python3 -m py_compile <file>" in syntax


def test_non_python_repair_keeps_task_check_without_python_preference(
    local_mode, workspace
):
    task = "Update the JavaScript package and verify with npm run build."
    malformed = '[{"description":"Edit","commands":["echo edit"],"verification":"echo ok","expected_files":[]}]'
    reasons = ["unsupported_step_command in steps [1]"]
    repair = PlannerService.build_planning_repair_prompt_with_metadata(
        task, malformed, workspace, rejection_reasons=reasons
    ).prompt
    compact = PlannerService.build_compact_planning_repair_prompt(
        malformed,
        rejection_reasons=reasons,
        task_description=task,
        project_dir=workspace,
    )
    for prompt in (repair, compact):
        assert "npm run build" in prompt
        assert render_repair_verification_contract() in prompt
        assert "one to four" in prompt
        assert "prefer python3 -m pytest" not in prompt.lower()


@pytest.mark.parametrize("route", ["local_mode", "c2_mode"])
def test_brittle_command_repair_keeps_task_check_and_command_contract(
    request, route, workspace
):
    request.getfixturevalue(route)
    sent = []

    class Runtime:
        backend_descriptor = get_backend_descriptor("openai_chat_completions")

        async def invoke_prompt(self, prompt, *args, **kwargs):
            sent.append(prompt)
            return {"output": "[]"}

    reasons = ["Plan contains brittle heredoc-heavy or malformed commands"]
    PlannerService.repair_output(
        runtime_service=Runtime(),
        task_description=(
            "Update the JavaScript package and verify with npm run build."
        ),
        malformed_output='[{"description":"Edit","commands":["cat > a.js <<EOF"]}]',
        project_dir=workspace,
        timeout_seconds=10,
        logger=logging.getLogger("test.brittle_command_repair"),
        emit_live=lambda *args, **kwargs: None,
        reason="plan_validation_failed",
        rejection_reasons=reasons,
    )

    prompt = sent[0]
    assert "verify with npm run build" in prompt
    assert "## EXECUTION CAPABILITY CONTRACT" in prompt
    guidance = prompt.split("Brittle inline Python command repair:", 1)[1]
    guidance = guidance.split("Strict output schema", 1)[0]
    assert "pytest" not in guidance
    assert "py_compile" not in guidance


def test_inline_python_repair_names_only_checks_the_route_admits(c2_mode, workspace):
    prompt = PlannerService.build_planning_repair_prompt(
        TASK,
        malformed_output="[]",
        project_dir=workspace,
        rejection_reasons=["Step [1]: brittle inline Python (brittle_inline_python)."],
    )
    assert "A Python check can use `python3 -m pytest -q`." in prompt
    assert "py_compile" not in prompt
