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

import pytest

from app.services.orchestration.planning.change_prompt import build_change_prompt
from app.services.orchestration.planning.task_bootstrap_contract import (
    BootstrapTaskType,
    _expected_test_reason,
    explicit_test_writing_requirement,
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


@pytest.mark.parametrize(
    "text",
    ("Do not add new tests.", "No additional tests are required."),
)
def test_greenfield_explicit_prohibition_does_not_require_tests(text):
    task = f"Create the slugify module in src/slug.py. {text}"
    assert (
        _expected_test_reason(
            bootstrap_task_type=BootstrapTaskType.SOURCE_CODE,
            task_prompt=task,
            existing_files=set(),
        )
        is None
    )


@pytest.mark.parametrize(
    ("text", "required"),
    [
        ("Do not change or add any test.", False),
        ("Never edit, remove or add tests.", False),
        ("Do not change the parser or write new tests.", False),
        ("Do not extend the test suite.", False),
        ("Do not modify or delete existing tests and add tests for it.", True),
        ("Do not update the README, add tests to tests/test_x.py.", True),
        ("Do not change foo when a or b is set and add tests for it.", True),
    ],
)
def test_a_prohibition_covers_what_follows_or(text, required):
    assert explicit_test_writing_requirement(text).required is required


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


@pytest.mark.parametrize("required", [True, False])
def test_first_pass_planning_states_required_test_work(local_mode, pagekit, required):
    task = _u3_task() if required else "Rename the page window helper."
    prompt = build_change_prompt(task, pagekit)

    assert ("Required test work" in prompt) is required


# --- Planning Repair -----------------------------------------------------------------
