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
    bounded_debug_repair_ops_authority_rejection,
    build_bounded_debug_repair_changed_file_context,
    build_bounded_debug_repair_prompt_with_metadata,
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
WINDOWS = "bounded_execution_debug_repair_changed_file_context_windows"
COMPLETE = "bounded_execution_debug_repair_changed_file_context_complete_paths"
TRUNCATED = "bounded_execution_debug_repair_changed_file_context_truncated_paths"
CHARS = "bounded_execution_debug_repair_changed_file_context_chars"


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


def _context(project_dir, envelope=None, operations=None, paths=None):
    paths = paths or [PAGING, "pagekit/__init__.py"]
    return build_bounded_debug_repair_changed_file_context(
        envelope or _envelope(project_dir),
        prior_source_paths=paths,
        allowed_source_paths=paths,
        accepted_operations=operations,
    )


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


def test_entering_behaviour_without_operations_is_the_prefix(u3):
    rendered, metadata = _context(u3)
    section = _section(rendered, PAGING)
    assert "[TRUNCATED: 1197 of 1744 characters shown; not complete" in section
    assert "def page_window" not in section
    assert PAGING not in metadata[WINDOWS]


def test_appended_function_is_shown_without_a_traceback(u3):
    rendered, metadata = _context(u3, operations=_u3_step1_ops())
    section = _section(rendered, PAGING)
    content = (u3 / PAGING).read_text()
    appended = _u3_step1_ops()[0]["content"].strip("\n")
    assert appended in section
    assert appended in content
    assert "lines " in section and "not complete source truth]" in section
    window = metadata[WINDOWS][PAGING]
    assert window["selection"] == "changed_region"
    assert window["operation_lines"] == [
        content[: content.index(appended)].count("\n") + 1
    ]
    # Still truncated: a changed-region window is not complete source.
    assert PAGING in metadata[TRUNCATED]
    assert PAGING not in metadata[COMPLETE]
    # The short __init__.py stays complete.
    assert "pagekit/__init__.py" in metadata[COMPLETE]


def test_existing_bounds_are_kept(u3):
    rendered, metadata = _context(u3, operations=_u3_step1_ops())
    assert metadata[CHARS] == len(rendered) <= 3000
    body = _section(rendered, PAGING).split("\n", 2)[2]
    assert len(body) <= 1200 + 200  # visible bytes plus two boundary lines
    visible = [
        line for line in body.split("\n") if not line.startswith("[TRUNCATION BOUNDARY")
    ]
    assert len("\n".join(visible)) <= 1200


def test_replacement_beyond_the_prefix_is_shown(tmp_path):
    _seed(tmp_path)
    old = '        raise ValueError("page number out of range")'
    op = {
        "op": "replace_in_file",
        "path": PAGING,
        "old": old,
        "new": '        raise ValueError(f"page {number} out of range")',
    }
    _apply(tmp_path, [{**op}])
    padding = "\n".join(f"# padding line {n:03d} {'.' * 40}" for n in range(12))
    content = (tmp_path / PAGING).read_text()
    (tmp_path / PAGING).write_text(
        content.replace('"""Offset', padding + '\n"""Offset', 1)
    )
    rendered, metadata = _context(tmp_path, operations=[op])
    section = _section(rendered, PAGING)
    assert op["new"] in section
    assert "def paginate" in section
    assert metadata[WINDOWS][PAGING]["selection"] == "changed_region"


def test_semantic_replace_is_located_by_its_new_text(tmp_path):
    _seed(tmp_path)
    old = '        raise ValueError("page number out of range")'
    new = '        raise ValueError("page index out of range")'
    _apply(
        tmp_path, [{"op": "replace_in_file", "path": PAGING, "old": old, "new": new}]
    )
    content = (tmp_path / PAGING).read_text()
    (tmp_path / PAGING).write_text("# pad\n" * 30 + content)
    op = {"op": "replace_in_file", "path": PAGING, "selector": {"x": 1}, "new": new}
    rendered, metadata = _context(tmp_path, operations=[op])
    assert new in _section(rendered, PAGING)
    assert metadata[WINDOWS][PAGING]["selection"] == "changed_region"


def test_traceback_anchor_still_wins(u3):
    content = (u3 / PAGING).read_text()
    paginate_line = content[: content.index("def paginate")].count("\n") + 2
    envelope = _envelope(
        u3,
        pytest_excerpt=(
            f"{PAGING}:{paginate_line}: in paginate\nE   ValueError: per_page"
        ),
    )
    rendered, metadata = _context(u3, envelope=envelope, operations=_u3_step1_ops())
    assert metadata[WINDOWS][PAGING]["selection"] == "traceback_local"
    assert "def paginate" in _section(rendered, PAGING)


def test_ambiguous_anchor_falls_back_to_the_prefix(u3):
    content = (u3 / PAGING).read_text()
    appended = _u3_step1_ops()[0]["content"]
    (u3 / PAGING).write_text(content + appended)  # the same text twice
    rendered, metadata = _context(u3, operations=_u3_step1_ops())
    section = _section(rendered, PAGING)
    assert "characters shown; not complete source truth]" in section
    assert metadata[WINDOWS][PAGING] == {
        "selection": "prefix",
        "changed_region": "operation_anchor_ambiguous",
    }


def test_source_that_no_longer_matches_falls_back_to_the_prefix(u3):
    content = (u3 / PAGING).read_text()
    (u3 / PAGING).write_text(content.replace("window_size", "size"))
    rendered, metadata = _context(u3, operations=_u3_step1_ops())
    assert metadata[WINDOWS][PAGING] == {
        "selection": "prefix",
        "changed_region": "operation_anchor_not_found",
    }
    assert "def page_window" not in _section(rendered, PAGING)


def test_write_file_alone_has_no_anchor_and_keeps_the_prefix(u3):
    content = (u3 / PAGING).read_text()
    op = {"op": "write_file", "path": PAGING, "content": content}
    entering, _ = _context(u3)
    rendered, metadata = _context(u3, operations=[op])
    assert rendered == entering
    assert PAGING not in metadata[WINDOWS]


def test_write_then_append_anchors_on_the_append(u3):
    content = (u3 / PAGING).read_text()
    appended = _u3_step1_ops()[0]["content"]
    ops = [
        {"op": "write_file", "path": PAGING, "content": content[: -len(appended)]},
        _u3_step1_ops()[0],
    ]
    rendered, metadata = _context(u3, operations=ops)
    assert metadata[WINDOWS][PAGING]["selection"] == "changed_region"
    assert "def page_window" in _section(rendered, PAGING)


def _line_of(content: str, text: str) -> int:
    stripped = text.lstrip()
    return content[: content.index(stripped)].count("\n") + 1


def test_multiple_regions_that_fit_are_shown_together(tmp_path):
    _seed(tmp_path)
    old = '        raise ValueError("page number out of range")'
    new = '        raise ValueError("page index out of range")'
    ops = [
        {"op": "replace_in_file", "path": PAGING, "old": old, "new": new},
        _u3_step1_ops()[0],
    ]
    _apply(tmp_path, ops)
    content = (tmp_path / PAGING).read_text()
    rendered, metadata = _context(tmp_path, operations=ops)
    window = metadata[WINDOWS][PAGING]
    assert window["selection"] == "changed_region"
    assert window["operation_lines"] == [
        _line_of(content, new),
        _line_of(content, ops[1]["content"]),
    ]
    assert window["dropped_operation_lines"] == []
    section = _section(rendered, PAGING)
    assert new in section and "def page_window" in section


def test_distant_regions_keep_the_latest_operation_and_report_the_other(tmp_path):
    _seed(tmp_path)
    old = '"""Offset pagination over an in-memory sequence."""'
    new = '"""Offset pagination over an in-memory list."""'
    ops = [
        {"op": "replace_in_file", "path": PAGING, "old": old, "new": new},
        _u3_step1_ops()[0],
    ]
    _apply(tmp_path, ops)
    content = (tmp_path / PAGING).read_text()
    rendered, metadata = _context(tmp_path, operations=ops)
    window = metadata[WINDOWS][PAGING]
    assert window["selection"] == "changed_region"
    assert window["operation_lines"] == [_line_of(content, ops[1]["content"])]
    assert window["dropped_operation_lines"] == [_line_of(content, new)]
    section = _section(rendered, PAGING)
    assert "def page_window" in section
    assert new not in section


def test_multiple_files_each_get_their_own_anchor(u3):
    links = u3 / "pagekit" / "links.py"
    added = "\n\ndef last_page(page: Page) -> int:\n    return page.total_pages\n"
    links.write_text("# pad " + "x" * 1300 + "\n" + links.read_text() + added)
    ops = [
        *_u3_step1_ops(),
        {"op": "append_file", "path": "pagekit/links.py", "content": added},
    ]
    paths = [PAGING, "pagekit/links.py", "pagekit/__init__.py"]
    rendered, metadata = _context(u3, operations=ops, paths=paths)
    assert metadata[WINDOWS][PAGING]["selection"] == "changed_region"
    assert metadata[CHARS] <= 3000
    assert metadata[WINDOWS]["pagekit/links.py"]["selection"] == "changed_region"
    assert "def last_page" in _section(rendered, "pagekit/links.py")
    assert "def page_window" in _section(rendered, PAGING)


def test_missing_source_file_is_skipped(u3):
    (u3 / PAGING).unlink()
    rendered, metadata = _context(u3, operations=_u3_step1_ops())
    assert (
        PAGING
        not in metadata["bounded_execution_debug_repair_changed_file_context_paths"]
    )


def test_short_complete_file_is_unchanged(tmp_path):
    _seed(tmp_path)
    op = {"op": "append_file", "path": "pagekit/links.py", "content": "\nX = 1\n"}
    _apply(tmp_path, [op])
    paths = ["pagekit/links.py"]
    entering, _ = _context(tmp_path, paths=paths)
    rendered, metadata = _context(tmp_path, operations=[op], paths=paths)
    assert rendered == entering
    assert metadata[COMPLETE] == ["pagekit/links.py"]


def test_changed_region_window_grants_no_whole_file_authority(u3):
    _, metadata = _context(u3, operations=_u3_step1_ops())
    assert (
        bounded_debug_repair_ops_authority_rejection(
            [{"op": "write_file", "path": PAGING, "content": "x = 1\n"}],
            authority=None,
            project_dir=u3,
            complete_source_paths=metadata[COMPLETE],
        )
        == "missing_source_provenance"
    )


def test_bounded_prompt_builder_passes_operations(u3):
    result = build_bounded_debug_repair_prompt_with_metadata(
        _envelope(u3),
        source_edit_context=True,
        prior_source_paths=[PAGING, "pagekit/__init__.py"],
        accepted_operations=_u3_step1_ops(),
    )
    assert "def page_window" in result.prompt
    assert result.metadata[WINDOWS][PAGING]["selection"] == "changed_region"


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
    ("step_changes", "prompt_opening"),
    [
        # The step's verification fails: bounded Debug Repair prompt.
        ({"verification": ACCEPTANCE}, "one minimal debug repair step"),
        # The step's command fails as pytest: diff-scoped Debug Repair prompt.
        (
            {"commands": [ACCEPTANCE], "verification": ACCEPTANCE},
            "exactly one structured source repair object",
        ),
    ],
    ids=["bounded", "diff_scoped"],
)
@pytest.mark.parametrize("with_operations", [True, False], ids=["ops", "no_ops"])
def test_production_loop_prompt_shows_the_appended_function(
    db_session,
    tmp_path,
    monkeypatch,
    step_changes,
    prompt_opening,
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
    assert prompt_opening in prompt.split("\n", 1)[0]
    # The verification really ran and failed on an assertion in the test file.
    assert "assert page_window(_page(1, 10), 2) == [1, 2, 3, 4, 5]" in prompt
    if not with_operations:
        # Counterfactual entering behaviour: the leading prefix only.
        assert "[TRUNCATED: 1197 of 1744 characters shown; not complete" in prompt
        assert "def page_window" not in prompt.split(f"--- {PAGING}\n", 1)[1]
        return
    content = (project_dir / PAGING).read_text()
    appended = _u3_step1_ops()[0]["content"].strip("\n")
    assert appended in content
    section_start = prompt.index(f"--- {PAGING}\n")
    section = prompt[section_start : section_start + 1800]
    assert "not complete source truth]" in section
    assert "def page_window(page: Page, radius: int) -> List[int]:" in section
    assert "return list(range(start, end + 1))" in section
