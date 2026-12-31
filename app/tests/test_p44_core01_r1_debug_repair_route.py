"""P44-CORE-01-R1 R1-B: a Debug Repair is route-admitted before mutation.

A step whose Sandbox check passed but whose expected file is missing has the
failure class ``unknown``. P52-ARCH-12: it goes through the one bounded repair,
with the same limits as every other failure.

These tests drive the production ``execute_step_loop`` in C2 mode with the
CORE-01 offline harness (fake Sandbox Gateway, recording fake runtimes).
"""

from __future__ import annotations

import json

import pytest

from app.tests.test_p44_core01_typed_refusal_routing import (
    PYTEST,
    _gateway,
    _loop,
    _result,
    _run,
    c2_env,  # noqa: F401  (fixture)
)

PY_COMPILE = "python3 -m py_compile src/demo.py"
MISSING_FILE_STEP = {"expected_files": ["src/demo.py", "src/missing.py"]}


def _answer(**item) -> list[dict]:
    return [{"output": json.dumps([{"diagnosis": "Scripted.", **item}])}]


@pytest.mark.parametrize("command", ["cat src/demo.py", PY_COMPILE])
def test_a_command_cannot_answer_a_missing_source_file(
    db_session, tmp_path, monkeypatch, c2_env, command  # noqa: F811
):
    gateway = _gateway(monkeypatch, [_result("SUCCESS", 0, "1 passed")])
    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        step_changes=MISSING_FILE_STEP,
        debug_responses=_answer(
            title="Inspect", command=command, verification_command=PYTEST
        ),
    )

    result = _run(ctx)

    assert result["status"] == "failed", result
    assert runtime.prompts == [] and len(debug_runtime.prompts) == 1
    assert gateway.calls == []


def test_a_repair_cannot_write_a_file_the_accepted_plan_does_not(
    db_session, tmp_path, monkeypatch, c2_env  # noqa: F811
):
    gateway = _gateway(monkeypatch, [_result("SUCCESS", 0, "1 passed")])
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        step_changes=MISSING_FILE_STEP,
        debug_responses=_answer(
            repair_type="ops_fix",
            ops=[{"op": "write_file", "path": "src/missing.py", "content": "X = 1\n"}],
        ),
    )

    result = _run(ctx)

    assert result["reason"] == "debug_repair_authority_refused"
    assert runtime.prompts == [] and len(debug_runtime.prompts) == 1
    assert not (project_dir / "src" / "missing.py").exists()
    assert gateway.calls == []


def test_local_repair_with_py_compile_verification_is_admitted(
    db_session, tmp_path, monkeypatch
):
    """Local mode: the local executor admits py_compile."""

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
