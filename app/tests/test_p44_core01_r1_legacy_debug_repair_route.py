"""P44-CORE-01-R1 R1-B: legacy Debug Repair is route-admitted before mutation.

C2 reaches the legacy (non-bounded) Debug Repair path whenever the failure
envelope is not Debug-Repair-eligible (class ``unknown``), for example a step
whose Sandbox verification passed but whose expected file is missing. That
path had no route check: ``bounded_debug_repair_command_authority_rejection``
re-admitted a changed command or verification only through the local executor
predicate, the repair ops and verification were written into the step, and
the retry applied the ops before the C2 route refused the new verification.

These tests drive the production ``execute_step_loop`` in C2 mode with the
CORE-01 offline harness (fake Sandbox Gateway, recording fake runtimes).
"""

from __future__ import annotations

import json

import pytest

from app.tests.test_p44_core01_typed_refusal_routing import (
    PYTEST,
    _StructuredRuntime,
    _gateway,
    _loop,
    _result,
    _run,
    c2_env,  # noqa: F401  (fixture)
)

PY_COMPILE = "python3 -m py_compile src/demo.py"
# Verification passes, but an expected file is absent: the envelope class is
# ``unknown``, which is not Debug-Repair-eligible, so the legacy prompt runs.
MISSING_FILE_STEP = {"expected_files": ["src/demo.py", "src/missing.py"]}


def _legacy_responses(monkeypatch, responses):
    """The legacy prompt goes to the Execution runtime's ``execute_task``."""

    queue = list(responses)

    async def execute_task(self, prompt, timeout_seconds=None, **kwargs):
        self.prompts.append(str(prompt))
        # Past the queued repairs the model returns unparseable output.
        return {"status": "completed", **(queue.pop(0) if queue else {"output": "?"})}

    monkeypatch.setattr(_StructuredRuntime, "execute_task", execute_task)


def _legacy_ops_fix(verification: str) -> dict:
    return {
        "output": json.dumps(
            {
                "fix_type": "ops_fix",
                "analysis": "raise the timeout margin",
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "src/demo.py",
                        "old": "VALUE = 3\n",
                        "new": "VALUE = 1  # repaired\n",
                    }
                ],
                "verification": verification,
            }
        )
    }


def _legacy_command_fix(command: str) -> dict:
    return {
        "output": json.dumps(
            {
                "fix_type": "command_fix",
                "analysis": "inspect the module",
                "fix": command,
                "verification": PYTEST,
            }
        )
    }


@pytest.mark.parametrize(
    "response",
    [_legacy_command_fix("cat src/demo.py"), _legacy_command_fix(PY_COMPILE)],
    ids=["refused_inspection_command", "refused_verification_command"],
)
def test_c2_legacy_repair_with_route_refused_action_is_rejected_before_mutation(
    db_session, tmp_path, monkeypatch, c2_env, response  # noqa: F811
):
    gateway = _gateway(monkeypatch, [_result("SUCCESS", 0, "1 passed")])
    _legacy_responses(monkeypatch, [response])
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        step_changes=MISSING_FILE_STEP,
    )

    result = _run(ctx)

    # One legacy debugging prompt, on the Execution runtime; no bounded prompt.
    assert len(runtime.prompts) == 1
    assert "Execution Mode:\ndebugging" in runtime.prompts[0]
    assert debug_runtime.prompts == []
    assert result["status"] == "failed", result
    assert "# repaired" not in (project_dir / "src" / "demo.py").read_text()
    # No retry and no second repair call for a deterministically refused action.
    assert gateway.calls == []
    assert "debug_repair_command_not_authorized" in str(
        ctx.orchestration_state.abort_reason
    )


# P46C-05A: an ops repair keeps the accepted verification whatever it answers.
@pytest.mark.parametrize("answered", [PYTEST, PY_COMPILE])
def test_c2_legacy_ops_repair_retries_with_the_accepted_verification(
    db_session, tmp_path, monkeypatch, c2_env, answered  # noqa: F811
):
    _gateway(monkeypatch, [])
    _legacy_responses(monkeypatch, [_legacy_ops_fix(answered)])
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        step_changes=MISSING_FILE_STEP,
    )

    result = _run(ctx)

    assert debug_runtime.prompts == []
    assert "Execution Mode:\ndebugging" in runtime.prompts[0]
    # The admitted repair is applied and the step retried (it still lacks its
    # expected file, so a second legacy prompt runs and the existing
    # non-actionable-fix terminal ends it).
    assert "# repaired" in (project_dir / "src" / "demo.py").read_text()
    assert len(runtime.prompts) == 2
    assert ctx.orchestration_state.plan[0]["verification"] == PYTEST
    assert result["status"] == "failed"
    assert "debug_repair_command_not_authorized" not in str(
        ctx.orchestration_state.abort_reason
    )


def test_local_legacy_repair_with_py_compile_verification_is_unchanged(
    db_session, tmp_path, monkeypatch
):
    """Local mode: the local executor admits py_compile, as before."""

    from app.services.orchestration.phases.execution_debug_repair import (
        bounded_debug_repair_command_authority_rejection,
    )
    from app.services.orchestration.phases.execution_loop import (
        _debug_repair_command_is_admitted,
    )

    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "demo.py").write_text("VALUE = 3\n", encoding="utf-8")

    assert (
        bounded_debug_repair_command_authority_rejection(
            {"fix_type": "ops_fix", "verification": PY_COMPILE},
            {"commands": [], "verification": PYTEST},
            command_is_admitted=lambda command: _debug_repair_command_is_admitted(
                command, tmp_path
            ),
        )
        is None
    )
