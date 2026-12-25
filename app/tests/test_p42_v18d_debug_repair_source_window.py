"""P42-V18-D: bounded Debug Repair shows the failing region of a long file.

A changed file over the 1200-character per-file budget used to be shown as
its leading prefix only, so a failing function further down was never in the
prompt and no exact ``replace_in_file`` anchor could be copied for it.  When
verification output names a line of an authorized source file, the excerpt is
now a line-aligned window of the file's exact current bytes around that line,
within the same per-file and total budgets.  The file stays [TRUNCATED], so a
whole-file ``write_file`` is still refused and stale anchors still fail.
"""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

from app.services.orchestration.diagnostics.debug_feedback import DebugFeedbackEnvelope
from app.services.orchestration.phases.execution_debug_repair import (
    _bounded_debug_repair_stale_replace_issues,
)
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

PATH = "src/demo.py"
HEAD = '"""Demo module."""\n\n\n' + "".join(
    f"def helper_{index}(value: str) -> str:\n"
    f"    return value.replace('{index}', '-')\n\n\n"
    for index in range(24)
)
TARGET = (
    "def value(text: str) -> str:\n"
    "    chars = []\n"
    "    for char in text:\n"
    "        if char == '#':\n"
    "            raise ValueError('comment')\n"
    "        chars.append(char)\n"
    "    return ''.join(chars)  # end-of-value\n"
)
TAIL = "\n\ndef trailer() -> int:\n    return 1\n"
SOURCE = HEAD + TARGET + TAIL
RAISE_LINE = SOURCE[: SOURCE.index("raise ValueError")].count("\n") + 1
CHECK = "        if char == '#':\n            raise ValueError('comment')\n"
FIXED = "        if char == '#':\n            break\n"
WINDOW_KEY = "bounded_execution_debug_repair_changed_file_context_windows"


def _write(project_dir, relative_path: str, content: str) -> None:
    path = project_dir / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _envelope(project_dir, **overrides) -> DebugFeedbackEnvelope:
    values = {
        "task_execution_id": 418,
        "task_id": 418,
        "step_index": 2,
        "failure_phase": "execution",
        "failed_command": "python3 -m pytest -q",
        "workspace_path": str(project_dir),
        "failure_class": "pytest_failure",
        "pytest_excerpt": f"{PATH}:{RAISE_LINE}: ValueError",
    }
    values.update(overrides)
    return DebugFeedbackEnvelope(**values)


def _section(rendered: str, path: str) -> tuple[str, str]:
    """Return (label, visible source) for ``path``; boundary lines removed."""

    block = rendered.split(f"--- {path}\n", 1)[1].split("\n--- ", 1)[0]
    label, rest = block.split("\n", 1)
    visible = "\n".join(
        line for line in rest.split("\n") if not line.startswith("[TRUNCATION")
    )
    return label, visible


def test_fixture_is_long_and_its_target_is_beyond_the_prefix():
    assert len(SOURCE) > 1200
    assert SOURCE.index("def value(") > 1200


def test_stale_and_ambiguous_anchors_are_still_rejected(tmp_path):
    _write(tmp_path, PATH, SOURCE)
    # The window is current bytes; text from an earlier version is not there.
    stale = CHECK.replace("'#'", "'!'")
    shifted = CHECK.replace("\n            raise", "\n           raise")
    for old in (stale, shifted):
        issues = _bounded_debug_repair_stale_replace_issues(
            [{"op": "replace_in_file", "path": PATH, "old": old, "new": FIXED}],
            tmp_path,
        )
        assert [issue["reason"] for issue in issues] == ["old_text_not_found"]
    # Ambiguity is still the executor's exact-occurrence rule, unchanged.
    assert SOURCE.count("    return value.replace(") > 1


STEP_FAILURE = {
    "status": "failed",
    "output": (
        "F                                                    [100%]\n"
        "    def test_value():\n"
        ">       assert value('a #b') == 'a '\n"
        f"{PATH}:{RAISE_LINE}: in value\n"
        "    raise ValueError('comment')\n"
        "E   ValueError: comment\n"
        "FAILED tests/test_demo.py::test_value"
    ),
    "error": "ValueError: comment",
    "returncode": 1,
}


def _copy_check_from_primary(prompt: str) -> dict:
    """Copy ``old`` exactly from the changed-file context the model received."""

    context = prompt[prompt.index("## CURRENT SOURCE") :]
    start = context.index("        if char == '#':\n")
    old = context[start : context.index("('comment')\n", start) + len("('comment')\n")]
    return {
        "output": json.dumps(
            [
                {
                    "diagnosis": "Scripted diagnosis.",
                    "repair_type": "ops_fix",
                    "ops": [
                        {
                            "op": "replace_in_file",
                            "path": PATH,
                            "old": old,
                            "new": FIXED,
                        }
                    ],
                    "verification_command": f"python3 -m py_compile {PATH}",
                }
            ]
        )
    }


def test_production_loop_primary_anchor_copied_from_the_window_applies(
    db_session, tmp_path, monkeypatch
):
    runtime = _FakeRuntime([dict(STEP_FAILURE)])
    debug_runtime = _CopyingDebugRepairRuntime([_copy_check_from_primary])
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=[PATH],
        step_overrides={
            "description": "Verify the value tests pass",
            "commands": ["custom-test-command"],
            "verification": "",
            "ops": [],
        },
    )
    source_path = ctx.orchestration_state.project_dir / PATH
    source_path.parent.mkdir(parents=True)
    source_path.write_text(SOURCE, encoding="utf-8")
    ctx = dataclasses.replace(
        ctx,
        restore_workspace_snapshot_if_needed=lambda reason: source_path.write_text(
            SOURCE, encoding="utf-8"
        ),
    )
    sc = SimpleNamespace(ctx=ctx)

    result = _run(sc.ctx)

    primary = debug_runtime.prompts[0]
    assert f"### {PATH} (" in primary
    assert TARGET.rstrip("\n") in primary
    assert result["status"] == "completed", result
    assert len(debug_runtime.prompts) == 1  # no stale-anchor correction needed
    assert source_path.read_text(encoding="utf-8") == SOURCE.replace(CHECK, FIXED)
    assert _rejection_reasons(sc.ctx) == []
