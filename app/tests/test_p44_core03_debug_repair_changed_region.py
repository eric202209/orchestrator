"""P44-CORE-03 G2: Debug Repair shows the changed region without a traceback.

``build_bounded_debug_repair_changed_file_context`` windows a truncated file
around a traceback line (V18-D, REPAIR-01).  Without a usable line reference it
showed the leading prefix, so a function appended past the 1200-char per-file
bound was invisible (P43-PRODUCT-25A U3: ``paging.py`` 1744 chars after the
append, shown as a 1197-char prefix that hid ``page_window``).

Fixture (adapted historical, labelled): the frozen U3 ``pagekit`` baseline and
the retained U3 step-1 ops (``append_file paging.py`` + ``replace_in_file
__init__.py``), byte-exact and sha-pinned.  The retained step's verification
was ``py_compile``, a C2 refusal that CORE-01 now keeps out of Debug Repair;
here it is replaced by the Task's admitted acceptance command, which really
runs and fails on an assertion in the test file.  No provider is called.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.models import TaskCheckpoint
from app.services.orchestration.diagnostics.debug_feedback import (
    DebugFeedbackEnvelope,
)
from app.services.orchestration.phases import execution_loop
from app.tests.phase33c4_test_helpers import executor_test_authority
from app.tests.test_p43_product25a_r1_c2_verification_admission import _u3_plan
from app.tests.test_p44_core01_typed_refusal_routing import (
    _run,
    _StructuredRuntime,
)
from app.tests.test_phase7f_debug_feedback import (
    _FakeDebugRepairRuntime,
    _install_role_owned_debug_runtime,
    _make_run_context,
)

FIXTURES = Path(__file__).parent / "fixtures" / "p44_core03" / "u3_baseline"
BASELINE = {
    "pagekit/__init__.py": (
        "pagekit___init__.py.txt",
        "bb56dfd07a50321fad5fee035ebf3876e097c810671e5c113656e1aed6b80d26",
    ),
    "pagekit/links.py": (
        "pagekit_links.py.txt",
        "e73abdccf77ae5d06cf9d8cb8cbd8e123b10a95843abbfd7e952b6edb4dd71ec",
    ),
    "pagekit/paging.py": (
        "pagekit_paging.py.txt",
        "a47f42db35281eb0ff5843fa671d841edb7484c25462d5951e7776bd1005739d",
    ),
    "tests/test_page_window_acceptance.py": (
        "tests_test_page_window_acceptance.py.txt",
        "f1d7e1540ac4b713f72646fe621ba0e03e582e8357d41b41e097025950cc6096",
    ),
}
PAGING = "pagekit/paging.py"
ACCEPTANCE = "python -m pytest tests/test_page_window_acceptance.py -q"
COMPLETE = "bounded_execution_debug_repair_changed_file_context_complete_paths"
TRUNCATED = "bounded_execution_debug_repair_changed_file_context_truncated_paths"


def _seed(project_dir: Path) -> None:
    for relative, (name, sha) in BASELINE.items():
        raw = (FIXTURES / name).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == sha
        target = project_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def _u3_step1_ops() -> list[dict]:
    return _u3_plan()[0]["ops"]


def _apply(project_dir: Path, ops: list[dict]) -> None:
    for op in ops:
        path = project_dir / op["path"]
        if op["op"] == "append_file":
            path.write_text(path.read_text() + op["content"])
        elif op["op"] == "write_file":
            path.write_text(op["content"])
        else:
            text = path.read_text()
            assert text.count(op["old"]) == 1
            path.write_text(text.replace(op["old"], op["new"]))


def _envelope(project_dir: Path, **overrides) -> DebugFeedbackEnvelope:
    values = {
        "task_execution_id": 1,
        "task_id": 1,
        "step_index": 0,
        "failure_phase": "execution",
        "failure_class": "pytest_failure",
        "failed_command": ACCEPTANCE,
        "pytest_excerpt": (
            "tests/test_page_window_acceptance.py:24: AssertionError\n"
            "FAILED tests/test_page_window_acceptance.py::"
            "test_window_shifts_at_the_start"
        ),
        "changed_files": [PAGING, "pagekit/__init__.py"],
        "workspace_path": str(project_dir),
    }
    values.update(overrides)
    return DebugFeedbackEnvelope(**values)


def _section(rendered: str, path: str) -> str:
    start = rendered.index(f"--- {path}\n")
    end = rendered.find("\n--- ", start + 1)
    return rendered[start : end if end >= 0 else None]


@pytest.fixture
def u3(tmp_path):
    _seed(tmp_path)
    _apply(tmp_path, _u3_step1_ops())
    return tmp_path


# ---------------------------------------------------------------------------
# Builder-level behaviour
# ---------------------------------------------------------------------------


def test_fixture_reproduces_the_u3_post_append_file(u3):
    content = (u3 / PAGING).read_text()
    assert len(content) == 1744
    assert content.index("def page_window") > 1200


def test_accepted_operations_cover_the_failed_step_and_earlier():
    from app.services.orchestration.phases.execution_debug_repair import (
        _bounded_debug_repair_accepted_operations,
    )

    class State:
        plan = [
            {"ops": [{"op": "append_file", "path": "a.py", "content": "x"}]},
            {
                "ops": [
                    {"op": "replace_in_file", "path": "b.py", "old": "1", "new": "2"}
                ]
            },
            {"ops": [{"op": "write_file", "path": "c.py", "content": "y"}]},
        ]

    ops = _bounded_debug_repair_accepted_operations(State(), 1)
    assert [op["path"] for op in ops] == ["a.py", "b.py"]


# ---------------------------------------------------------------------------
# Production loop: genuine executed failure, actual outgoing prompt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "step_changes",
    [
        # The step's verification fails, or its command fails as pytest.
        {"verification": ACCEPTANCE},
        {"commands": [ACCEPTANCE], "verification": ACCEPTANCE},
    ],
    ids=["verification", "command"],
)
@pytest.mark.parametrize("with_operations", [True, False], ids=["ops", "no_ops"])
def test_production_loop_prompt_shows_the_appended_function(
    db_session,
    tmp_path,
    monkeypatch,
    step_changes,
    with_operations,
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    if not with_operations:
        monkeypatch.setattr(
            execution_loop,
            "_bounded_debug_repair_accepted_operations",
            lambda *args: [],
        )
    step = {**_u3_plan()[0], **step_changes}
    runtime = _StructuredRuntime()
    debug_runtime = _FakeDebugRepairRuntime(
        [{"output": json.dumps({"repair_type": "no_fix"})}]
    )
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=list(step["expected_files"]),
        step_overrides=step,
    )
    project_dir = Path(ctx.orchestration_state.project_dir)
    _seed(project_dir)
    # The helper grants append targets as new files; U3 appends to existing
    # files, so the accepted grants are rebuilt as existing_mutable.
    checkpoint = (
        db_session.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == ctx.task_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .one()
    )
    authority = executor_test_authority(
        project_dir,
        list(step["ops"]),
        plan=ctx.orchestration_state.plan,
        existing_paths=list(step["expected_files"]),
    )
    checkpoint.state_snapshot = json.dumps(
        {
            "stage": "plan",
            "status": "accepted",
            "details": {"accepted_path_authority": authority.to_dict()},
        }
    )
    db_session.flush()
    ctx.restore_workspace_snapshot_if_needed = lambda reason: None

    _run(ctx)

    assert runtime.prompts == []
    assert debug_runtime.prompts, "the executed failure did not reach Debug Repair"
    prompt = debug_runtime.prompts[0]
    # The verification really ran and failed on an assertion in the test file.
    assert "assert page_window(_page(1, 10), 2) == [1, 2, 3, 4, 5]" in prompt
    content = (project_dir / PAGING).read_text()
    appended = _u3_step1_ops()[0]["content"].strip("\n")
    assert appended in content
    section = prompt[prompt.index(f"### {PAGING} (") :]
    assert appended in section
    assert "def page_window(page: Page, radius: int) -> List[int]:" in section
    assert "return list(range(start, end + 1))" in section
