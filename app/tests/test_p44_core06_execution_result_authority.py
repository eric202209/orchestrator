"""P44-CORE-06: execution-result status authority (provider-free).

The Orchestrator-owned local channels (read-only inspection, simple
verification, local shell) and structured file ops return an authoritative
``status``. Before this correction ``execute_step_loop`` passed every step
result through ``coerce_execution_step_result``, the model-prose recovery
heuristic. That heuristic rewrote a deterministic ``completed`` to ``failed``
when the output contained ``error:`` (the P44-EVAL-08 ``cat`` of a test file
with ``except ValueError:``). It also rewrote a deterministic ``failed`` to
``success`` when the output contained ``status: success`` or ``step complete``.

Every test drives the production ``execute_step_loop``. The fake runtimes
record every provider-facing prompt, and none of them reaches a provider.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.services.agents.agent_backends import get_backend_descriptor
from app.tests.test_p44_core01_typed_refusal_routing import (  # noqa: F401
    _StructuredRuntime,
    c2_env,
)
from app.tests.test_phase7f_debug_feedback import (
    _FakeDebugRepairRuntime,
    _FakeRuntime,
    _install_role_owned_debug_runtime,
    _extract_structured_text,
    _make_run_context,
    _normalize_step,
)
from app.tests.phase33c4_test_helpers import execute_step_loop_with_observed_baselines

# P44-EVAL-08 fixture ``tests/test_format.py`` (clockfmt), vendored byte-exact.
EVAL08_TEST_FORMAT = (
    "from clockfmt.format import format_duration\n"
    "\n"
    "\n"
    "def test_formats_seconds_only():\n"
    '    assert format_duration(5) == "5s"\n'
    "\n"
    "\n"
    "def test_formats_mixed_duration():\n"
    '    assert format_duration(90) == "1m 30s"\n'
    "\n"
    "\n"
    "def test_rejects_negative_duration():\n"
    "    try:\n"
    "        format_duration(-1)\n"
    "    except ValueError:\n"
    "        pass\n"
    "    else:\n"
    '        raise AssertionError("negative durations must be rejected")\n'
)
EVAL08_TEST_FORMAT_SHA256 = (
    "ebddbe42f744c8fc09bab4d7246b7c9e56e95a5ba58c1df7c432d36bdbc25356"
)

MARKER_TEXTS = {
    "error_colon": "error: this line only documents an error\n",
    "failed_colon": "failed: this line only documents a failure\n",
    "status_failed": "status: failed\n",
    # The coercer also merged parsed JSON into the result, overwriting status.
    "json_status_failed": '{"status": "failed", "error": "fixture value"}\n',
    "exception_handler_source": (
        "try:\n    run()\nexcept KeyError:\n    pass\nexcept RuntimeError:\n    raise\n"
    ),
    "failure_documentation": (
        "## Troubleshooting\n\nIf the build failed: rerun it.\n"
        "Error: messages are printed to stderr.\nStatus: failed means retry.\n"
    ),
}


class _DebugRuntime(_FakeDebugRepairRuntime):
    """Also answers the legacy Debug Repair route, which calls ``execute_task``."""

    async def execute_task(self, prompt, **kwargs):
        return await self.invoke_prompt(prompt)


def _context(db_session, tmp_path, monkeypatch, *, step, runtime=None, debug=()):
    runtime = runtime or _StructuredRuntime()
    debug_runtime = _DebugRuntime(list(debug))
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=step.pop("expected_files", []),
        step_overrides={"commands": [], "verification": "", "ops": [], **step},
    )
    return (
        ctx,
        execution,
        runtime,
        debug_runtime,
        Path(ctx.orchestration_state.project_dir),
    )


def _write(project_dir: Path, relative: str, content: str) -> None:
    target = project_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _run_loop(ctx):
    return execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )


# --- Group A: the original P44-EVAL-08 failure ------------------------------------------


def test_eval08_inspection_of_except_valueerror_stays_completed(
    db_session, tmp_path, monkeypatch
):
    assert (
        hashlib.sha256(EVAL08_TEST_FORMAT.encode("utf-8")).hexdigest()
        == EVAL08_TEST_FORMAT_SHA256
    )
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "description": "Inspect the existing format tests",
            "commands": ["cat tests/test_format.py"],
            "verification": "test -f tests/test_format.py",
        },
    )
    _write(project_dir, "tests/test_format.py", EVAL08_TEST_FORMAT)

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    completed = ctx.orchestration_state.execution_results
    assert [(r.status, r.attempt) for r in completed] == [("success", 1)]
    assert "except ValueError:" in completed[0].output


# --- Group B: deterministic success with failure-like output ----------------------------


@pytest.mark.parametrize("label", sorted(MARKER_TEXTS))
def test_inspection_success_is_not_reinterpreted(
    db_session, tmp_path, monkeypatch, label
):
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={"commands": ["cat docs/notes.md"]},
    )
    _write(project_dir, "docs/notes.md", MARKER_TEXTS[label])

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    assert ctx.orchestration_state.execution_results[0].attempt == 1


@pytest.mark.parametrize("label", sorted(MARKER_TEXTS))
def test_simple_verification_success_is_not_reinterpreted(
    db_session, tmp_path, monkeypatch, label
):
    command = "python -m pytest -q -s tests/test_markers.py"
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={"commands": [command], "verification": command},
    )
    _write(
        project_dir,
        "tests/test_markers.py",
        f"def test_prints_markers():\n    print({MARKER_TEXTS[label]!r})\n",
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    assert ctx.orchestration_state.execution_results[0].attempt == 1


def test_local_shell_success_is_not_reinterpreted(db_session, tmp_path, monkeypatch):
    ctx, _, runtime, debug_runtime, _ = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={"commands": ['echo "error: failed: status: failed"']},
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    assert ctx.orchestration_state.execution_results[0].attempt == 1


def test_structured_op_then_inspection_success_is_not_reinterpreted(
    db_session, tmp_path, monkeypatch
):
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "commands": ["cat src/handler.py"],
            "expected_files": ["src/handler.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/handler.py",
                    "old": "    pass\n",
                    "new": "    return None\n",
                }
            ],
        },
    )
    _write(
        project_dir,
        "src/handler.py",
        "def handle():\n    try:\n        run()\n    except ValueError:\n    pass\n",
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    completed = ctx.orchestration_state.execution_results
    assert completed[0].files_changed == ["src/handler.py"]


# --- Group C: deterministic failure with success-like output ----------------------------


# A genuine failure enters Debug Repair; these answers propose no repair.
NO_REPAIR = [{"output": "no repair available"}] * 8


def _assert_failed_without_success(ctx, result, runtime):
    assert result["status"] != "completed", result
    assert runtime.prompts == []
    assert ctx.orchestration_state.execution_results == []
    assert ctx.orchestration_state.current_step_index == 0


def test_inspection_failure_with_success_marker_stays_failed(
    db_session, tmp_path, monkeypatch
):
    ctx, _, runtime, _, _ = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": ['cat "status: success.txt"']},
    )

    result = _run_loop(ctx)

    _assert_failed_without_success(ctx, result, runtime)


def test_local_shell_failure_with_success_marker_stays_failed(
    db_session, tmp_path, monkeypatch
):
    ctx, _, runtime, _, _ = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": ['mv "Step complete" dest.txt']},
    )

    result = _run_loop(ctx)

    _assert_failed_without_success(ctx, result, runtime)


@pytest.mark.parametrize(
    "printed",
    [
        "status: success",
        "Step complete",
        "Files changed: none\nVerification results: completed, success, passed",
    ],
)
def test_simple_verification_failure_with_success_marker_stays_failed(
    db_session, tmp_path, monkeypatch, printed
):
    command = "python -m pytest -q -s tests/test_markers.py"
    ctx, _, runtime, _, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": [command], "verification": command},
    )
    _write(
        project_dir,
        "tests/test_markers.py",
        f"def test_prints_then_fails():\n    print({printed!r})\n    assert False\n",
    )

    result = _run_loop(ctx)

    _assert_failed_without_success(ctx, result, runtime)


def test_simple_verification_failure_with_empty_output_stays_failed(
    db_session, tmp_path, monkeypatch
):
    command = 'python -c "import sys; sys.exit(1)"'
    ctx, _, runtime, _, _ = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": [command], "verification": command},
    )

    result = _run_loop(ctx)

    _assert_failed_without_success(ctx, result, runtime)


def test_simple_verification_timeout_stays_failed(db_session, tmp_path, monkeypatch):
    from app.services.orchestration.phases import execution_local_steps

    monkeypatch.setattr(
        execution_local_steps.settings, "LOCAL_VERIFICATION_TIMEOUT_SECONDS", 1
    )
    command = "python -m pytest -q -s tests/test_slow.py"
    ctx, _, runtime, _, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": [command], "verification": command},
    )
    _write(
        project_dir,
        "tests/test_slow.py",
        "import time\n\n\ndef test_slow():\n"
        "    print('status: success', flush=True)\n    time.sleep(30)\n",
    )

    result = _run_loop(ctx)

    _assert_failed_without_success(ctx, result, runtime)


@pytest.mark.usefixtures("c2_env")
def test_c2_inspection_refusal_keeps_typed_routing(db_session, tmp_path, monkeypatch):
    ctx, _, runtime, debug_runtime, _ = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={"commands": ['cat "status: success.txt"']},
    )

    result = _run_loop(ctx)

    assert result["status"] == "failed", result
    assert result["reason"] == "verification_unsupported_operation"
    assert result["verification_refusal"]["capture_error"] == (
        "sandbox_gateway_rejected"
    )
    assert runtime.prompts == [] and debug_runtime.prompts == []


def test_structured_op_failure_stays_failed(db_session, tmp_path, monkeypatch):
    ctx, _, runtime, _, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        debug=NO_REPAIR,
        step={
            "expected_files": ["src/demo.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/demo.py",
                    "old": "status: success\n",
                    "new": "VALUE = 2\n",
                }
            ],
        },
    )
    _write(project_dir, "src/demo.py", "VALUE = 1\n")

    result = _run_loop(ctx)

    assert result == {
        "reason": "non_actionable_code_fix_for_structured_ops",
        "status": "failed",
    }
    assert ctx.orchestration_state.execution_results == []
    # The legacy Debug Repair route prompts through the Execution runtime; the
    # step itself was never dispatched to it.
    assert len(runtime.prompts) == 1
    assert runtime.prompts[0].startswith("Objective:\nDiagnose the failed")


# --- Group D: runtime-dispatched model prose keeps its recovery --------------------------


class _AgentRuntime(_FakeRuntime):
    backend_descriptor = get_backend_descriptor("local_openclaw")


def _runtime_step():
    # ``make`` is admitted by no local channel, so the step is runtime-dispatched.
    return {"commands": ["make build"]}


def test_runtime_prose_success_marker_is_recovered(db_session, tmp_path, monkeypatch):
    runtime = _AgentRuntime(
        [{"status": "failed", "output": "Status: success\nFiles changed: none"}]
    )
    ctx, _, _, debug_runtime, _ = _context(
        db_session, tmp_path, monkeypatch, step=_runtime_step(), runtime=runtime
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert len(runtime.prompts) == 1 and debug_runtime.prompts == []
    assert ctx.orchestration_state.execution_results[0].status == "success"


def test_runtime_prose_failure_marker_is_recovered(db_session, tmp_path, monkeypatch):
    runtime = _AgentRuntime(
        [{"status": "completed", "output": "Error: make: *** No rule to make target"}]
    )
    ctx, _, _, _, _ = _context(
        db_session, tmp_path, monkeypatch, step=_runtime_step(), runtime=runtime
    )

    result = _run_loop(ctx)

    assert result["status"] != "completed", result
    assert ctx.orchestration_state.execution_results == []
    assert ctx.orchestration_state.current_step_index == 0


def test_runtime_json_prose_is_merged(db_session, tmp_path, monkeypatch):
    runtime = _AgentRuntime(
        [
            {
                "status": "failed",
                "output": 'Done.\n```json\n{"status": "completed", '
                '"output": "built", "files_changed": []}\n```',
            }
        ]
    )
    ctx, _, _, debug_runtime, _ = _context(
        db_session, tmp_path, monkeypatch, step=_runtime_step(), runtime=runtime
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert debug_runtime.prompts == []
    assert ctx.orchestration_state.execution_results[0].output == "built"


# --- Group E: cross-phase compatibility --------------------------------------------------


def test_ops_only_write_file_step_completes(db_session, tmp_path, monkeypatch):
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "expected_files": ["notes.md"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "notes.md",
                    "content": "error: documented\nstatus: failed\n",
                }
            ],
        },
    )

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    completed = ctx.orchestration_state.execution_results[0]
    assert completed.files_changed == ["notes.md"]
    assert completed.output.startswith("write_file notes.md")


def test_ops_only_replace_with_marker_path_completes(db_session, tmp_path, monkeypatch):
    # replace_in_file output is not covered by the old ``write_file`` early return.
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "expected_files": ["docs/error:log.md"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "docs/error:log.md",
                    "old": "draft\n",
                    "new": "entry\n",
                }
            ],
        },
    )
    _write(project_dir, "docs/error:log.md", "draft\n")

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []


def test_inspection_still_skips_declared_verification(
    db_session, tmp_path, monkeypatch
):
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "commands": ["cat README.md"],
            "verification": "test -f does-not-exist.txt",
        },
    )
    _write(project_dir, "README.md", "error: none\n")

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
