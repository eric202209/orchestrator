"""P44-CORE-02: one interpretation of an explicit new-test requirement.

Before this correction three predicates read the Task text independently:
the Bootstrap/Validator gate (``_has_explicit_new_test_writing_intent``), the
Planning Repair quotation (``_TEST_REQUIREMENT_RE``), and the greenfield
Bootstrap predicate (``_has_explicit_code_test_intent``). The gate missed the
retained U3 wording ("add focused tests", "The new tests must fail ..."), so
a test-less Plan was accepted; first-pass Planning was never told about the
requirement at all.

These tests drive the existing entry points: Bootstrap ``_expected_test_reason``,
``ValidatorService.validate_plan`` (Task 1 Bootstrap and later-Task gate), the
rendered first-pass Planning prompts, and the Planning Repair prompt.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.agents.agent_backends import get_backend_descriptor
from app.services.orchestration.context.assembly import assemble_planning_prompt
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.repair_prompts import (
    _build_requested_test_target_guidance,
    _task_test_requirement_lines,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    EXPECTED_TEST_REASON_EXISTING_PROJECT_TESTS_PRESENT,
    EXPECTED_TEST_REASON_EXPLICIT_CODE_TEST_INTENT,
    BootstrapTaskType,
    _expected_test_reason,
    _has_explicit_code_test_intent,
    _has_explicit_new_test_writing_intent,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_p43_product25a_r1_c2_verification_admission import (
    INIT,
    PAGING,
    STRUCTURED,
    _u3_plan,
    _with_verification,
)

FIXTURE = Path(__file__).parent / "fixtures" / "p44_core02" / "u3_task.txt"
# Vendored verbatim from the retained P43-PRODUCT-18 U3 task.txt.
U3_TASK_SHA256 = "de75b875ea45bd92f88df89b91f6b866b0fd06ca37a7602dee885a5d64f7a29f"
ACCEPTANCE = "tests/test_page_window_acceptance.py"
PYTEST_ACCEPTANCE = f"python -m pytest {ACCEPTANCE} -q"

REQUIRES_NEW_TESTS = (
    "Tests should be added for the reported defect.",
    # Retained U3 sentences.
    "Add `page_window(page, radius)` next to the existing navigation helper "
    "`page_numbers`, export it from the `pagekit` package, and add focused tests.",
    "The new tests must fail on the current code and pass after the change.",
    # Representative explicit requirements.
    "Add regression tests for the reported defect.",
    "Write tests covering the new behavior.",
    "Add focused tests for boundary conditions.",
    "Extend the existing test suite with cases for the new behavior.",
    "Include unit tests for the new function.",
    "New tests must fail before the fix and pass afterward.",
    "Write two small tests for slugify.",
    # Mixed requirements.
    "Add regression tests without modifying protected acceptance tests.",
    "Run existing tests and add new boundary-condition tests.",
    "Do not modify existing test files; add a separate regression test file.",
)
NO_NEW_TEST_REQUIREMENT = (
    "Run the existing tests.",
    "Ensure all existing tests pass.",
    "Inspect the existing tests.",
    "Fix the failing implementation.",
    "Do not add new tests.",
    "Do not modify existing tests.",
    "No additional tests are required.",
    "Existing tests already cover the requested behavior.",
    "Add tests if needed.",
    "Optionally, add tests for the helper.",
    "If you want, you could add a regression test.",
    "Previously, contributors would add tests by hand; this task only fixes the bug.",
    "The existing focused tests cover the parser.",
    "Run the tests for the parser module.",
    "Fix the failing tests.",
    # Modifying existing tests is a different responsibility (LWA1 fixture D).
    "Update automated tests.",
    "Verify with python -m pytest -q.",
)


def _u3_task() -> str:
    text = FIXTURE.read_text(encoding="utf-8")
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == U3_TASK_SHA256
    return text


@pytest.fixture
def c2_mode(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)


@pytest.fixture
def pagekit(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "pagekit").mkdir(parents=True)
    (root / "pagekit" / "__init__.py").write_text(INIT, encoding="utf-8")
    (root / "pagekit" / "paging.py").write_text(PAGING, encoding="utf-8")
    (root / "pagekit" / "links.py").write_text(
        "def page_numbers(page):\n    return []\n", encoding="utf-8"
    )
    (root / "tests").mkdir()
    (root / ACCEPTANCE).write_text("def test_x():\n    assert True\n", encoding="utf-8")
    return root


# --- Interpretation -----------------------------------------------------------------


@pytest.mark.parametrize("text", REQUIRES_NEW_TESTS)
def test_explicit_new_test_requirement_is_recognised_consistently(text):
    assert _has_explicit_new_test_writing_intent(text), text
    # Repair quotes exactly what the gate decided.
    assert _task_test_requirement_lines(text) == [text], text
    # Bootstrap with existing tests present applies the same fact.
    assert (
        _expected_test_reason(
            bootstrap_task_type=BootstrapTaskType.SOURCE_CODE,
            task_prompt=text,
            all_paths={"src/app.py"},
            existing_files={"tests/test_existing.py"},
            source_candidates=["src/app.py"],
        )
        == EXPECTED_TEST_REASON_EXPLICIT_CODE_TEST_INTENT
    )


@pytest.mark.parametrize("text", NO_NEW_TEST_REQUIREMENT)
def test_non_requirements_are_not_converted_into_test_writing(text):
    assert not _has_explicit_new_test_writing_intent(text), text
    assert _task_test_requirement_lines(text) == [], text
    assert (
        _expected_test_reason(
            bootstrap_task_type=BootstrapTaskType.SOURCE_CODE,
            task_prompt=text,
            all_paths={"src/app.py"},
            existing_files={"tests/test_existing.py"},
            source_candidates=["src/app.py"],
        )
        == EXPECTED_TEST_REASON_EXISTING_PROJECT_TESTS_PRESENT
    )


@pytest.mark.parametrize(
    "text",
    ("Do not add new tests.", "No additional tests are required."),
)
def test_greenfield_explicit_prohibition_does_not_require_tests(text):
    task = f"Create the slugify module in src/slug.py. {text}"
    assert not _has_explicit_code_test_intent(task)


def test_u3_task_requirement_sentences():
    lines = _task_test_requirement_lines(_u3_task(), limit=5)

    assert _has_explicit_new_test_writing_intent(_u3_task())
    assert any(line.endswith("and add focused tests.") for line in lines)
    assert (
        "The new tests must fail on the current code and pass after the change."
        in lines
    )
    # The acceptance prohibition and contract lines are not requirements.
    assert not any(ACCEPTANCE in line for line in lines)


def test_passive_test_requirement_reaches_rendered_planning_and_admission(
    local_mode, pagekit
):
    task = "Fix the page window behavior. Tests should be added for the defect."
    prompts = _render(pagekit, task)
    assert all("Tests should be added" in prompt for prompt in prompts.values())
    assert all("Required test work" in prompt for prompt in prompts.values())
    rejected = _validate(_plan(), pagekit, task, first=False)
    assert rejected.status != "accepted"
    accepted = _validate(_plan(NEW_TEST_STEP), pagekit, task, first=False)
    assert accepted.status == "accepted", _reasons(accepted)


# --- Plan admission (production path) -----------------------------------------------


NEW_TEST_STEP = {
    "step_number": 4,
    "description": "Add focused tests for page_window",
    "commands": ["python -m pytest tests/test_page_window.py -q"],
    "verification": "python -m pytest tests/test_page_window.py -q",
    "rollback": None,
    "expected_files": ["tests/test_page_window.py"],
    "ops": [
        {
            "op": "write_file",
            "path": "tests/test_page_window.py",
            "content": (
                "from pagekit import page_window\nfrom pagekit.paging import Page\n\n\n"
                "def test_radius_zero():\n"
                "    page = Page(number=3, per_page=10, total_items=100)\n"
                "    assert page_window(page, 0) == [3]\n"
            ),
        }
    ],
}
ACCEPTANCE_EDIT_STEP = {
    "step_number": 4,
    "description": "Extend the acceptance tests",
    "commands": [PYTEST_ACCEPTANCE],
    "verification": PYTEST_ACCEPTANCE,
    "rollback": None,
    "expected_files": [ACCEPTANCE],
    "ops": [
        {
            "op": "append_file",
            "path": ACCEPTANCE,
            "content": "\n\ndef test_more():\n    assert True\n",
        }
    ],
}


def _validate(plan, root, task, *, first):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=task,
        execution_profile="implementation",
        project_dir=root,
        title="U3 pagekit task",
        description=task,
        is_first_ordered_task=first,
        execution_topology=STRUCTURED,
    )


def _plan(extra=None, *, c2=False):
    plan = _u3_plan()
    if c2:
        plan = _with_verification(plan, PYTEST_ACCEPTANCE)
    if extra is not None:
        plan.append(copy.deepcopy(extra))
    return plan


def _reasons(verdict) -> str:
    return " | ".join(getattr(verdict, "verdict", verdict).reasons or [])


@pytest.mark.parametrize("first", (True, False), ids=["bootstrap", "later_task"])
@pytest.mark.parametrize("c2", (False, True), ids=["local", "c2"])
def test_u3_test_less_plan_is_repairable_for_the_missing_tests(
    monkeypatch, pagekit, first, c2
):
    if c2:
        monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
        monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    else:
        monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)

    verdict = _validate(_plan(c2=c2), pagekit, _u3_task(), first=first)

    assert verdict.status != "accepted"
    reasons = _reasons(verdict).lower()
    assert (
        "task1_bootstrap_missing_expected_test_files" in reasons
        or "bootstrap prompt asks for tests" in reasons
        or "explicitly requested regression or new tests" in reasons
    ), reasons


@pytest.mark.parametrize("first", (True, False), ids=["bootstrap", "later_task"])
def test_u3_plan_with_authorized_new_test_file_is_accepted(local_mode, pagekit, first):
    verdict = _validate(_plan(NEW_TEST_STEP), pagekit, _u3_task(), first=first)

    assert verdict.status == "accepted", _reasons(verdict)


@pytest.mark.parametrize("first", (True, False), ids=["bootstrap", "later_task"])
def test_editing_the_protected_acceptance_test_does_not_satisfy_the_requirement(
    local_mode, pagekit, first
):
    verdict = _validate(_plan(ACCEPTANCE_EDIT_STEP), pagekit, _u3_task(), first=first)

    assert verdict.status != "accepted"


@pytest.mark.parametrize("first", (True, False), ids=["bootstrap", "later_task"])
def test_existing_test_verification_task_is_not_rejected_for_missing_new_tests(
    local_mode, pagekit, first
):
    task = (
        "Add `page_window(page, radius)` next to `page_numbers` and export it "
        "from the `pagekit` package. Ensure all existing tests pass. "
        "No additional tests are required."
    )
    verdict = _validate(_plan(), pagekit, task, first=first)

    assert verdict.status == "accepted", _reasons(verdict)


# --- First-pass Planning --------------------------------------------------------------


def _render(root: Path, task: str) -> dict[str, str]:
    runtime = SimpleNamespace(
        backend_descriptor=get_backend_descriptor("openai_chat_completions")
    )
    materialization = materialize_planner_source_context(
        root, task_description=task, workspace_identity=root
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
        prompt=task,
        workflow_profile="default",
        planning_adaptation_profile="openclaw_default",
        planner_source_materialization=materialization,
        read_only_observation=None,
    )

    def with_contract(prompt: str) -> str:
        return PlannerService.include_execution_capability_contract(
            prompt, runtime_service=runtime, project_dir=root
        )

    kwargs = {
        "project_dir": root,
        "prompt_profile": "local_qwen_json_array",
        "workspace_has_existing_files": True,
        "source_materialization": materialization,
    }
    full = PlannerService.apply_prompt_profile(
        assemble_planning_prompt(
            ctx, {"has_existing_files": True, "file_count": 4, "source_file_count": 4}
        ),
        "local_qwen_json_array",
    )
    return {
        "full": with_contract(full),
        "minimal": with_contract(
            PlannerService.build_minimal_planning_prompt(task, **kwargs)
        ),
        "ultra": with_contract(
            PlannerService.build_ultra_minimal_planning_prompt(task, **kwargs)
        ),
    }


@pytest.mark.parametrize("mode", ("local", "c2"))
def test_first_pass_planning_states_the_required_test_work(monkeypatch, pagekit, mode):
    if mode == "c2":
        monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
        monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    else:
        monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)

    for name, prompt in _render(pagekit, _u3_task()).items():
        assert "Required test work (" in prompt, name
        assert "and add focused tests." in prompt, name
        assert "running existing tests alone does not satisfy it" in prompt, name
        if mode == "c2":
            # CORE-01-R1 route-faithful wording is unchanged.
            for unavailable in ("rg --files", "npm run build", "py_compile"):
                assert unavailable not in prompt, (name, unavailable)


def test_first_pass_planning_adds_nothing_without_a_requirement(local_mode, pagekit):
    task = (
        "Add `page_window(page, radius)` next to `page_numbers`. "
        "Ensure all existing tests pass."
    )
    for name, prompt in _render(pagekit, task).items():
        assert "Required test work (" not in prompt, name


# --- Planning Repair -----------------------------------------------------------------


def test_repair_guidance_quotes_the_same_requirement(local_mode, pagekit):
    task = _u3_task()
    guidance = _build_requested_test_target_guidance(
        task_description=task, project_dir=pagekit, source_materialization=None
    )

    for line in _task_test_requirement_lines(task):
        assert f"- {line}" in guidance
    assert "The new tests must fail on the current code" in guidance
    assert f"{ACCEPTANCE} (protected acceptance; do not modify)" in guidance


def test_repair_guidance_invents_no_requirement(local_mode, pagekit):
    guidance = _build_requested_test_target_guidance(
        task_description="Fix the failing implementation. Add tests if needed.",
        project_dir=pagekit,
        source_materialization=None,
    )

    assert "Task test requirement:" not in guidance
