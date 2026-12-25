"""P43-REPAIR-01: bounded Debug Repair sees the call chain and the task contract.

On the retained P43-PRODUCT-12 Dotconf failure the bounded Debug Repair prompt
showed only the deepest traceback frame's window (``parser.py`` L95-128), no
accepted Task text, and a failure excerpt whose budget was consumed by
identical stdout/stderr copies.  The builder now shows the definitions of all
traceback frames of an implicated file that fit a fixed 2,400-char per-file
bound (outermost frames dropped first), the accepted Task text as a bounded
behavioral contract, and ``pytest_excerpt`` first with duplicate stderr
omitted.  Visibility grants no authority: the file stays [TRUNCATED].
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

from app.services.orchestration.diagnostics.debug_feedback import (
    DebugFeedbackEnvelope,
)
from app.tests import test_p42_v18d_debug_repair_source_window as v18d
from app.tests.test_p42_v17n_bounded_debug_repair_safety import _run
from app.tests.test_p42_v18b_debug_repair_prompt_fidelity import (
    _CopyingDebugRepairRuntime,
    _rejection_reasons,
)
from app.tests.test_phase7f_debug_feedback import (
    _FakeRuntime,
    _install_role_owned_debug_runtime,
    _make_run_context,
)

FIXTURE = (
    Path(__file__).parent / "fixtures" / "p43_repair_01_dotconf_p12_debug_repair.json"
)
PARSER_SHA256 = "462c42261be3fa316edeb24e715f45bc2fe4850660fa92dd559e0840a4113e48"
GENERATED_TEST_SHA256 = (
    "ae054ee0c5c084bd2f3ff61642b68ec9ce5d812399140868051eb569b65a2b4d"
)
TASK_SHA256 = "5bdc18ffcfaa0ecf82e036928f6803898d43f9eb3a02fcca31416b4085435eef"
PARSER = "dotconf/parser.py"
GENERATED_TEST = "tests/test_quoted_hash_regression.py"
WINDOW_KEY = "bounded_execution_debug_repair_changed_file_context_windows"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _workspace(tmp_path) -> DebugFeedbackEnvelope:
    fixture = _fixture()
    for relative, content in (
        (PARSER, fixture["parser_content"]),
        (GENERATED_TEST, fixture["generated_test_content"]),
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    values = dict(fixture["envelope"])
    values.pop("eligible_for_debug_repair")
    values["workspace_path"] = str(tmp_path)
    return DebugFeedbackEnvelope(**values)


def test_fixture_is_the_pinned_p12_dotconf_evidence():
    fixture = _fixture()
    assert _sha(fixture["parser_content"]) == PARSER_SHA256
    assert _sha(fixture["generated_test_content"]) == GENERATED_TEST_SHA256
    assert _sha(fixture["task_text"]) == TASK_SHA256
    assert fixture["envelope"]["task_execution_id"] == 408
    assert (
        fixture["envelope"]["stdout_excerpt"] == fixture["envelope"]["stderr_excerpt"]
    )


def test_production_loop_passes_the_accepted_task_text(
    db_session, tmp_path, monkeypatch
):
    runtime = _FakeRuntime([dict(v18d.STEP_FAILURE)])
    debug_runtime = _CopyingDebugRepairRuntime([v18d._copy_check_from_primary])
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=[v18d.PATH],
        step_overrides={
            "description": "Verify the value tests pass",
            "commands": ["custom-test-command"],
            "verification": "",
            "ops": [],
        },
    )
    source_path = ctx.orchestration_state.project_dir / v18d.PATH
    source_path.parent.mkdir(parents=True)
    source_path.write_text(v18d.SOURCE, encoding="utf-8")
    task_text = "Make value()  stop at '#'.\n- Preserve   other behavior."
    ctx = dataclasses.replace(
        ctx,
        prompt=task_text,
        restore_workspace_snapshot_if_needed=lambda reason: source_path.write_text(
            v18d.SOURCE, encoding="utf-8"
        ),
    )

    result = _run(ctx)

    primary = debug_runtime.prompts[0]
    assert f"## TASK\n{task_text}\n" in primary
    # The loop behavior pinned by V18-D is unchanged.
    assert result["status"] == "completed", result
    assert source_path.read_text(encoding="utf-8") == v18d.SOURCE.replace(
        v18d.CHECK, v18d.FIXED
    )
    assert _rejection_reasons(ctx) == []
