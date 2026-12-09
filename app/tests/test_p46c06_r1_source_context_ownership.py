"""P46C-06-R1: who owns source context, Plan-repair scope and Planning retry.

``fixtures/p46c06_r1/retained.json`` holds the frozen P46C-06 Task texts and
project bytes (Task A: the README bytes, other files by name only), Task A's
retained Discovery action and Task C's retained rejected Plan and repair answer.
Discovery and Plans are scripted: nothing here is live provider evidence.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.models import Task, TaskStatus
from app.services.orchestration.phases import planning_grounding_integration
from app.services.orchestration.phases import planning_repair_arbitration_control
from app.services.orchestration.phases.planning_support import _PlanningRetryState
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_ADMISSION_REQUIRED,
    MAX_FILE_BYTES,
)
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_MISSING,
    SOURCE_STATUS_NEW,
    materialize_planner_source_context,
)
from app.services.orchestration.validation.parsing import extract_structured_text
from app.services.orchestration.validation.validator import ValidatorService
from app.tests import test_arbitration_seam_fixes as seam
from app.tests import test_p46c01_c3_planning_circuit_breaker as c3
from app.tests.test_post33_d1r1_recovery_escalation_ceiling import (
    _FirstAttemptSelfTask,
    _make_ctx,
    _make_episode,
    _run_failure,
)

product = c3.product

FIXTURE = Path(__file__).parent / "fixtures/p46c06_r1/retained.json"
RETAINED = json.loads(FIXTURE.read_text(encoding="utf-8"))
TASKS = RETAINED["tasks"]
REPAIR_C = RETAINED["repair_c"]
REGRESSION = "planning_repair_materialization_regression"
EXAMPLE = "session_and_replay/inspect_checkpoints.py"
README = "scripts/README.md"


def _read(path: str) -> dict:
    return {"action": "read_file", "path": path}


def _write(root: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _frozen(root: Path, name: str) -> Path:
    task = TASKS[name]
    _write(root, task["files"])
    return _write(root, {path: "" for path in task["name_only_files"]})


def _prepare(root: Path, text: str, action: dict | None = None):
    """Production source preparation; only the Discovery answer is scripted."""

    calls: list[str] = []
    events: list[dict] = []

    class Planner:
        @staticmethod
        async def _execute_task_with_planning_lock(_runtime, prompt, **_kwargs):
            calls.append(prompt)
            return {
                "status": "completed",
                "output": (
                    action
                    if isinstance(action, str)
                    else json.dumps(action or {"action": "stop"})
                ),
            }

    ctx = SimpleNamespace(
        prompt=text,
        planner_contract=None,
        orchestration_state=SimpleNamespace(
            project_dir=str(root), project_context="", status=None, abort_reason=None
        ),
        runtime_service=SimpleNamespace(),
        read_only_discovery_completed=False,
        read_only_observation=None,
        emit_live=lambda *a, **k: None,
        logger=MagicMock(),
        db=None,
        session_id=None,
        task_id=None,
        task_execution_id=None,
        restore_workspace_snapshot_if_needed=None,
    )
    failure = planning_grounding_integration.prepare_planning_source_context(
        ctx=ctx,
        planning_timeout_seconds=30,
        extract_structured_text=extract_structured_text,
        planner_service=Planner,
        emit_phase_event=lambda *a, **k: events.append(k.get("details") or {}),
        materialize=materialize_planner_source_context,
        finalize_failure=lambda **k: None,
        run_typed_grounding=lambda _ctx: pytest.fail("typed grounding is not enabled"),
        fail_typed_grounding=lambda **k: pytest.fail("typed grounding is not enabled"),
    )
    materialization = getattr(ctx, "planner_source_materialization", None)
    return SimpleNamespace(
        failure=failure,
        calls=calls,
        admission=next(e for e in events if "discovery_admission" in e),
        files=materialization.file_map() if materialization else {},
        materialization=materialization,
    )


def _visible(result, path: str) -> bool:
    record = result.files.get(path)
    return record is not None and bool(record.content) and not record.truncated


def test_fixture_holds_the_retained_repair_answer():
    raw = REPAIR_C["repaired_plan_raw"]
    digest = hashlib.sha256(raw.encode()).hexdigest()
    assert digest == REPAIR_C["digests"]["repaired_plan_raw_sha256"]


# ── A: a mentioned path is not a required existing file ──────────────────────


def test_a_example_path_does_not_end_planning(tmp_path):
    root = _frozen(tmp_path, "a")

    result = _prepare(root, TASKS["a"]["text"], RETAINED["discovery_answer_a"])

    assert result.failure is None
    assert len(result.calls) == 1
    assert result.files[README].status == SOURCE_STATUS_EXISTING
    assert result.files[README].content
    # The unresolved mention stays visible as missing and creates nothing.
    assert result.files[EXAMPLE].status == SOURCE_STATUS_MISSING
    assert result.files[EXAMPLE].creation_authorized is False


def test_a_retained_fenced_discovery_supplies_source_context_to_planning(tmp_path):
    root = _frozen(tmp_path, "a")
    fenced = (
        "```json\n"
        + json.dumps(RETAINED["discovery_answer_a"], separators=(",", ":"))
        + "\n```"
    )

    result = _prepare(root, TASKS["a"]["text"], fenced)

    assert result.failure is None
    assert len(result.calls) == 1
    assert result.files[README].status == SOURCE_STATUS_EXISTING
    assert result.files[README].content.startswith(TASKS["a"]["files"][README][:1800])
    # P47-CORE-14: the whole bounded read region is shown through the shared
    # projection; it is truncated only where the file exceeds the read.
    assert result.files[README].truncated is (
        len(TASKS["a"]["files"][README].encode("utf-8")) > MAX_FILE_BYTES
    )
    assert result.files[README].version_identity
    assert result.files[README].content_hash


def test_a_unresolved_mention_grants_no_write(tmp_path):
    root = _frozen(tmp_path, "a")
    result = _prepare(root, TASKS["a"]["text"], RETAINED["discovery_answer_a"])
    plan = [
        {
            "step_number": 1,
            "description": "Create the script named in the example",
            "ops": [{"op": "write_file", "path": EXAMPLE, "content": "print(1)\n"}],
            "commands": [],
            "verification": None,
            "rollback": None,
            "expected_files": [EXAMPLE],
        }
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASKS["a"]["text"],
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=result.materialization,
    )

    assert not verdict.accepted
    assert any(EXAMPLE in str(value) for value in verdict.details.values())


@pytest.mark.parametrize(
    "text",
    [
        "Old name: `lib/old_name.py`. Update lib/core.py to return 2.",
        "Update lib/core.py so that it matches what lib/old_name.py returned.",
        "Update lib/core.py. Example: `core.py` becomes `lib/old_name.py`.",
        "Update lib/core.py. Do not change lib/old_name.py.",
        "Change lib/core.py to stop importing from lib/old_name.py.",
    ],
)
def test_a_stale_reference_next_to_the_real_target_is_tolerated(tmp_path, text):
    root = _write(tmp_path, {"lib/core.py": "def core():\n    return 1\n"})

    assert _prepare(root, text, _read("lib/core.py")).failure is None


@pytest.mark.parametrize(
    "text",
    [
        "Update lib/gone.py to return 2.",
        "Update lib/core.py and lib/gone.py to return 2.",
        "Update `lib/core.py`, `lib/gone.py` to return 2.",
        "Modify these files:\n- lib/core.py\n- lib/gone.py\n\nBoth return 2.",
        "See lib/core.py. Fix the return value in lib/gone.py.",
        "Inspect lib/gone.py and explain its behaviour.",
    ],
)
def test_a_required_missing_source_still_fails(tmp_path, text):
    root = _write(tmp_path, {"lib/core.py": "def core():\n    return 1\n"})
    action = _read("lib/core.py") if "core.py" in text else None

    result = _prepare(root, text, action)

    assert result.failure is not None
    assert "lib/gone.py:expected_path_missing" in (
        result.materialization.unavailable_reasons
    )


def test_a_contract_source_stays_required(tmp_path):
    root = _write(tmp_path, {"lib/core.py": "def core():\n    return 1\n"})

    materialization = materialize_planner_source_context(
        root,
        task_description="Improve lib/core.py.",
        expected_paths=["lib/gone.py"],
        supporting_paths=(),
    )

    assert not materialization.available


def test_a_intended_new_file_stays_admissible(tmp_path):
    root = _write(tmp_path, {"lib/core.py": "def core():\n    return 1\n"})

    result = _prepare(root, "Create lib/extra.py with a helper named extra.")

    assert result.failure is None and result.calls == []
    assert result.files["lib/extra.py"].status == SOURCE_STATUS_NEW


def _admit(root: Path, name: str, result, steps: list[dict]):
    return ValidatorService.validate_plan(
        steps,
        output_text=json.dumps(steps),
        task_prompt=TASKS[name]["text"],
        description=TASKS[name]["text"],
        execution_profile="full_lifecycle",
        project_dir=root,
        is_first_ordered_task=True,
        source_materialization=result.materialization,
    )


def _step(path: str, edits: list[tuple[str, str]], verification: str | None) -> dict:
    return {
        "step_number": 1,
        "description": f"Update {path}",
        "ops": [
            {"op": "replace_in_file", "path": path, "old": old, "new": new}
            for old, new in edits
        ],
        "commands": [],
        "verification": verification,
        "rollback": None,
        "expected_files": [path],
    }


def test_a_planning_handoff_accepts_the_readme_edit(tmp_path):
    root = _frozen(tmp_path, "a")
    result = _prepare(root, TASKS["a"]["text"], RETAINED["discovery_answer_a"])
    entry = "- `inspect_checkpoints.py`"
    assert TASKS["a"]["files"][README].count(entry) == 1

    verdict = _admit(
        root, "a", result, [_step(README, [(entry, f"- `{EXAMPLE}`")], None)]
    )

    assert verdict.accepted, verdict.reasons


# ── B: a named test is not the implementation ────────────────────────────────

IMPLEMENTATION = {"b": "cfgmerge/merge.py", "c": "invoicecalc/money.py"}


@pytest.mark.parametrize("name", ["b", "c"])
def test_b_frozen_task_discovers_its_implementation(tmp_path, name):
    root = _frozen(tmp_path, name)

    result = _prepare(root, TASKS[name]["text"], _read(IMPLEMENTATION[name]))

    assert result.admission["discovery_admission"] == DISCOVERY_ADMISSION_REQUIRED
    assert len(result.calls) == 1
    assert result.failure is None
    assert _visible(result, IMPLEMENTATION[name])


@pytest.mark.parametrize("name", ["b", "c"])
def test_b_implementation_is_supplied_when_discovery_rereads_the_test(tmp_path, name):
    root = _frozen(tmp_path, name)
    test = next(p for p in TASKS[name]["files"] if p in TASKS[name]["text"])

    result = _prepare(root, TASKS[name]["text"], _read(test))

    assert result.failure is None
    assert _visible(result, IMPLEMENTATION[name])
    limit = result.materialization.maximum_total_source_bytes
    assert result.materialization.materialized_source_bytes <= limit


def test_b_planning_handoff_accepts_the_reference_fix_without_new_tests(tmp_path):
    root = _frozen(tmp_path, "b")
    result = _prepare(root, TASKS["b"]["text"], _read("cfgmerge/merge.py"))
    edit = (
        "            result[key] = {**result[key], **value}",
        "            result[key] = deep_merge(result[key], value)",
    )
    check = "python -m pytest tests/test_merge.py -q"

    admitted = _admit(root, "b", result, [_step("cfgmerge/merge.py", [edit], check)])
    invented = _admit(
        root,
        "b",
        result,
        [_step("cfgmerge/merge.py", [("invented line", "other")], check)],
    )

    assert admitted.accepted, admitted.reasons
    assert not invented.accepted


PKG = {
    "pkg/__init__.py": "from .core import add\n",
    "pkg/core.py": "def add(a, b):\n    return a - b\n",
    "tests/test_add.py": (
        "from pkg import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    ),
    "docs/guide.md": "# Guide\n",
}


@pytest.mark.parametrize(
    "text",
    [
        "Fix the wrong sums.\n\nAcceptance: python -m pytest tests/test_add.py -q",
        "Fix the wrong sums.\n\nDone when `pytest tests/test_add.py` is green.",
        "tests/test_add.py::test_add fails. Correct the behaviour.",
        "Make tests/test_add.py pass without changing it.",
        "The test tests/test_add.py::test_add fails.",
        "Support negative numbers as covered by tests/test_add.py.",
        "Sums must be added, not subtracted. Optimize add. Run tests/test_add.py.",
        "Fix the addition so tests/test_add.py passes.",
        "Implement correct addition. See docs/guide.md and tests/test_add.py.",
        "Fix the sums and add a regression test in the new file tests/test_new.py.",
    ],
)
def test_b_no_acceptance_heading_is_needed(tmp_path, text):
    root = _write(tmp_path, PKG)

    result = _prepare(root, text, _read("pkg/core.py"))

    assert result.admission["discovery_admission"] == DISCOVERY_ADMISSION_REQUIRED
    assert _visible(result, "pkg/core.py")


@pytest.mark.parametrize(
    "text",
    [
        # sufficient: the implementation itself is named and complete
        "Fix add in pkg/core.py so that tests/test_add.py passes.",
        # documentation only
        "Update docs/guide.md to mention tests/test_add.py. Do not change code.",
        # tests only
        "Add a test for negative numbers to tests/test_add.py.",
        "Update tests/test_add.py to use parametrize.",
        "Refactor the assertions in tests/test_add.py.",
        # read-only
        "Review tests/test_add.py and report missing cases.",
        "Run tests/test_add.py and report the result.",
        "Run tests/test_add.py and write a short report.",
    ],
)
def test_b_tasks_without_an_unseen_implementation_skip_discovery(tmp_path, text):
    root = _write(tmp_path, PKG)

    result = _prepare(root, text)

    assert result.calls == []
    assert result.failure is None


def test_b_unreachable_implementation_fails_closed(tmp_path):
    """Every file behind the test is unreadable: no Plan is generated."""

    files = dict(PKG)
    files["tests/test_add.py"] = files["tests/test_add.py"].replace("pkg ", "pkg.core ")
    root = _write(tmp_path, files)
    (root / "pkg/core.py").write_bytes(b"def add(a, b):\n    return a - b\n#\x00\n")

    result = _prepare(root, "Make tests/test_add.py pass.", _read("tests/test_add.py"))

    assert result.failure is not None


def test_b_implementation_that_does_not_exist_yet_is_not_demanded(tmp_path):
    test = "from pkg.slug import slug\n\n\ndef test_slug():\n    assert slug('A')\n"
    root = _write(tmp_path, {"pkg/__init__.py": "", "tests/test_slug.py": test})

    result = _prepare(root, "Implement slugs so tests/test_slug.py passes.")

    assert len(result.calls) == 1
    assert result.failure is None


# ── C: a rejected Plan's targets are proposals ───────────────────────────────


def _arbitrate(monkeypatch, root, text, previous, repaired, *, position=1):
    seam._monkeypatch_append_event(monkeypatch)
    monkeypatch.setattr(
        planning_repair_arbitration_control,
        "_finalize_planning_terminal_failure",
        lambda *a, **k: None,
    )
    ctx = seam._ctx(
        plan=copy.deepcopy(repaired),
        project_dir=root,
        prompt=text,
        execution_profile="full_lifecycle",
        plan_position=position,
    )
    ctx.planner_contract = None
    repairs: list[dict] = []
    retry_state = _PlanningRetryState()
    retry_state.repair_prompt_used = True
    retry_state.last_repair_reason = "plan_contains_immediate_repair_issues"
    result = planning_repair_arbitration_control.arbitrate_planning_repair_candidate(
        ctx=ctx,
        retry_state=retry_state,
        previous_plan=copy.deepcopy(previous),
        immediate_repair_issues={},
        planning_phase_event=None,
        output_text=json.dumps(repaired),
        planning_timeout_seconds=60,
        prompt_profile=None,
        repair_planning_output=lambda **k: repairs.append(k) or {"output": "[]"},
    )
    return (result.get("result") or {}).get("reason"), result, retry_state, repairs


REGRESSION_TEST = {
    "step_number": 3,
    "description": "Add focused regression tests for half-up rounding",
    "ops": [
        {
            "op": "write_file",
            "path": "tests/test_discount_rounding.py",
            "content": (
                "from invoicecalc import apply_discount\n\n\n"
                "def test_half_cent_rounds_up():\n"
                "    assert apply_discount(1015, 10) == 914\n"
            ),
        }
    ],
    "commands": [],
    "verification": (
        "python -m pytest tests/test_discount_rounding.py "
        "tests/test_invoice_acceptance.py -q"
    ),
    "rollback": None,
    "expected_files": ["tests/test_discount_rounding.py"],
}


def _completed_repair() -> list[dict]:
    """The retained source correction plus the tests the Task asks for."""

    fix = copy.deepcopy(REPAIR_C["repaired_plan"][1])
    fix["step_number"] = 1
    fix["verification"] = "python -m pytest tests/test_invoice_acceptance.py -q"
    return [fix, {**copy.deepcopy(REGRESSION_TEST), "step_number": 2}]


@pytest.mark.parametrize("position", [1, 2])
def test_c_repair_may_correct_the_rejected_plans_target(
    tmp_path, monkeypatch, position
):
    reason, result, _state, _repairs = _arbitrate(
        monkeypatch,
        _frozen(tmp_path, "c"),
        TASKS["c"]["text"],
        REPAIR_C["previous_plan"],
        _completed_repair(),
        position=position,
    )

    assert reason is None
    assert result["action"] == "none"


def test_c_retained_repair_is_refused_for_its_missing_tests(tmp_path, monkeypatch):
    reason, result, state, repairs = _arbitrate(
        monkeypatch,
        _frozen(tmp_path, "c"),
        TASKS["c"]["text"],
        REPAIR_C["previous_plan"],
        REPAIR_C["repaired_plan"],
    )

    assert reason is None and result["action"] == "continue"
    # The existing bounded second pass, opened by the missing tests.
    assert state.last_repair_reason == (
        "post_repair_task1_bootstrap_contract_second_pass"
    )
    assert "asks for tests" in " ".join(repairs[0]["rejection_reasons"])


@pytest.mark.parametrize("position", [1, 2])
def test_c_retained_repair_is_never_an_admissible_plan(tmp_path, position):
    root = _frozen(tmp_path, "c")
    plan = REPAIR_C["repaired_plan"]
    verdict = ValidatorService.validate_plan(
        copy.deepcopy(plan),
        output_text=json.dumps(plan),
        task_prompt=TASKS["c"]["text"],
        execution_profile="full_lifecycle",
        project_dir=root,
        is_first_ordered_task=position == 1,
    )

    assert not verdict.accepted
    assert any("test" in reason.lower() for reason in verdict.reasons)


def _edit(path: str, op: str = "replace_in_file") -> dict:
    body = {"content": "x = 1\n"} if op == "write_file" else {"old": "a", "new": "b"}
    return {
        "step_number": 1,
        "description": "Change the source",
        "ops": [{"op": op, "path": path, **body}],
        "commands": [],
        "verification": "python -m pytest -q",
        "rollback": None,
        "expected_files": [path],
    }


SRC = {
    "pkg/__init__.py": "",
    "pkg/core.py": "a = 1\n",
    "pkg/other.py": "a = 1\n",
    "tests/test_fmt.py": "from pkg.formatters import fmt\n\n\ndef test_f():\n    fmt()\n",
}


@pytest.mark.parametrize(
    ("text", "previous", "repaired"),
    [
        ("Fix the sums in pkg/core.py.", _edit("pkg/core.py"), _edit("pkg/other.py")),
        # Phase 12H: the module an existing test imports may not be renamed.
        (
            "Fix the import error.",
            _edit("pkg/formatters.py", "write_file"),
            _edit("pkg/formatter.py", "write_file"),
        ),
        # No source change left at all.
        (
            "Fix the sums.",
            _edit("pkg/core.py"),
            {**_edit("pkg/core.py"), "ops": [], "expected_files": []},
        ),
    ],
    ids=["task-path", "imported-module", "no-source-left"],
)
def test_c_genuine_requirements_cannot_be_dropped(
    tmp_path, monkeypatch, text, previous, repaired
):
    root = _write(tmp_path, SRC)

    reason, *_rest = _arbitrate(
        monkeypatch, root, text, [previous], [repaired], position=2
    )

    assert reason == REGRESSION


def test_c_corrected_target_gains_no_authority_outside_the_project(tmp_path):
    root = _write(tmp_path / "project", SRC)
    plan = [_edit("../outside.py", "write_file")]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Fix the sums.",
        execution_profile="full_lifecycle",
        project_dir=root,
    )

    assert not verdict.accepted


# ── D: a deterministic refusal is not a transient failure ────────────────────


@pytest.mark.parametrize(
    ("reason", "retried"),
    [(REGRESSION, False), ("provider request failed: connection reset", True)],
)
def test_d_only_transient_failures_schedule_a_retry(db_session, reason, retried):
    project, session, task = _make_episode(db_session)
    ctx = _make_ctx(db_session, project, session, task)
    queued: list[int] = []

    raised = _run_failure(
        db_session,
        ctx,
        self_task=_FirstAttemptSelfTask(),
        reason=reason,
        queued=queued,
    )

    assert isinstance(raised, _FirstAttemptSelfTask.RetrySignal) is retried
    assert queued == []


# ── Product route ────────────────────────────────────────────────────────────


class _TaskCProvider(c3._Provider):
    """Task C: scripted Discovery, the retained first Plan, one repair answer."""

    repair_answer: str = ""

    async def execute_task(self, prompt, **kwargs):
        if "READ-ONLY DISCOVERY ONLY" in prompt:
            self.calls.append({"kind": "discovery", "prompt": prompt})
            output = json.dumps(_read("invoicecalc/money.py"))
        elif not any(call["kind"] == "planning" for call in self.calls):
            self.calls.append({"kind": "planning", "prompt": prompt})
            output = json.dumps(REPAIR_C["previous_plan"])
        else:
            return await super().execute_task(prompt, **kwargs)
        return {"status": "completed", "output": output}

    async def invoke_prompt(self, prompt, **kwargs):
        if kwargs.get("session_prefix") != "planning-repair":
            return await super().invoke_prompt(prompt, **kwargs)
        self.calls.append({"kind": "planning_repair", "prompt": prompt, **kwargs})
        return {"status": "completed", "output": self.repair_answer}


@pytest.mark.parametrize("complete", [True, False], ids=["with-tests", "retained"])
def test_task_c_through_the_product_route(product, monkeypatch, complete):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    c3._git(product.workspace, "rm", "-rq", ".")
    _frozen(product.workspace, "c")
    c3._git(product.workspace, "add", ".")
    identity = ("-c", "user.email=r1@example.invalid", "-c", "user.name=R1")
    c3._git(product.workspace, *identity, "commit", "-qm", "task c")
    task = product.db.get(Task, product.task_id)
    task.title = "Fix discount rounding in invoice totals"
    task.description = TASKS["c"]["text"]
    task.template_id = None
    product.db.commit()
    answer = (
        json.dumps(_completed_repair()) if complete else REPAIR_C["repaired_plan_raw"]
    )
    monkeypatch.setattr(_TaskCProvider, "repair_answer", answer)
    monkeypatch.setattr(c3, "_Provider", _TaskCProvider)

    attempt = product.attempt()

    assert attempt.calls[:3] == ["discovery", "planning", "planning_repair"]
    assert attempt.retries == []
    assert c3._reached_execution(attempt) is complete
    expected = TaskStatus.DONE if complete else TaskStatus.FAILED
    assert attempt.status is expected, attempt.metadata[-6:]
    assert REGRESSION not in json.dumps(attempt.metadata)
