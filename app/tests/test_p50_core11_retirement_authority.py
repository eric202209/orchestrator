"""P50-CORE-11 evidence-backed retirement and authority reconciliation."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.config import settings
from app.services.orchestration.coordinators.completion_coordinator import (
    CompletionCoordinator,
)
from app.services.orchestration.diagnostics.debug_feedback import (
    build_bounded_debug_repair_prompt_with_metadata,
    build_debug_feedback_envelope,
)
from app.services.orchestration.execution import step_support
from app.services.orchestration.phases import completion_flow
from app.services.orchestration.planning import repair_prompts
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.planning.planner import (
    PlannerService,
    PlanningRepairBudgetExceeded,
)
from app.services.orchestration.review_policy.change_sets import (
    decide_change_set_review,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskVerificationShapeViolation,
    normalize_step,
)
from app.tests.test_phase14b1_completion_coordinator import (
    _completion_registered_contract,
    _make_ctx,
    _make_validation_verdict,
    _NOOP_FN,
    _patch_coordinator_delegates,
)

FIXTURE_ADVICE = (
    "small_cli",
    "import_repair",
    "normalize_greeting",
    "argparse",
    "store_true",
    "Ada Lovelace",
    "HELLO",
)
STRUCTURED_PROTOCOL = "return repair_type/fix_type ops_fix with an ops array"


def _debug_prompt(root, *, failed, output, **options):
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=failed,
        return_code=1,
        stdout=output,
        changed_files=options.pop("changed", []),
        workspace_path=root,
    )
    return build_bounded_debug_repair_prompt_with_metadata(envelope, **options).prompt


# --- Debug Repair: no fixture answers, protocol independent of optional text -----


@pytest.mark.parametrize(
    ("module", "body", "test", "output"),
    [
        (
            "labels/render.py",
            "def shout(text):\n    return text\n",
            "from labels.render import shout\n\n\n"
            "def test_shout():\n    assert shout('ok') == 'OK'\n",
            "E       AssertionError: assert 'ok' == 'OK'\n"
            "FAILED tests/test_case.py::test_shout - uppercase expected",
        ),
        (
            "mailer/salute.py",
            "def greeting(name):\n    return name\n",
            "from mailer.salute import greeting\n\n\n"
            "def test_greeting():\n    assert greeting('Bo') == 'Hello, Bo!'\n",
            "E       AssertionError: assert 'Bo' == 'Hello, Bo!'\n"
            "FAILED tests/test_case.py::test_greeting - greeting differs",
        ),
    ],
    ids=["uppercase", "greeting"],
)
def test_unrelated_project_failures_get_no_fixture_answer(
    tmp_path, module, body, test, output
):
    for path, text in {module: body, "tests/test_case.py": test}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    prompt = _debug_prompt(
        tmp_path,
        failed="python -m pytest -q tests",
        output=output,
        changed=[module],
        prior_source_paths=[module],
    )
    assert output.splitlines()[0].strip() in prompt
    assert STRUCTURED_PROTOCOL in prompt
    for advice in FIXTURE_ADVICE:
        assert advice not in prompt


def test_protocol_follows_eligibility_not_optional_contract_text(tmp_path):
    # No source path or test is known, so no optional source contract renders.
    source = _debug_prompt(
        tmp_path,
        failed="python -m pytest -q tests",
        output="E   AssertionError: assert 1 == 2\nFAILED tests/test_x.py::test_x",
        source_edit_context=True,
    )
    assert "Possible source repair path" not in source
    assert STRUCTURED_PROTOCOL in source

    # A missing third-party dependency keeps the command-only route.
    dependency = _debug_prompt(
        tmp_path,
        failed="python -m pytest -q tests",
        output="ModuleNotFoundError: No module named 'yaml'",
    )
    assert STRUCTURED_PROTOCOL not in dependency
    assert "command_fix" in dependency


# --- Verification obligations are refused, not coerced ---------------------------

MALFORMED = [["python -m pytest -q"], {"command": "pytest"}, 3]


@pytest.mark.parametrize("value", MALFORMED)
def test_sanitizer_keeps_a_malformed_obligation_for_the_typed_refusal(tmp_path, value):
    (step,) = sanitize_common_plan_issues(
        [
            {
                "description": "Change it",
                "commands": ["python -m pytest -q"],
                "verification": value,
                "expected_files": ["a.py"],
            }
        ]
    )
    assert step["verification"] == value
    with pytest.raises(TaskVerificationShapeViolation):
        normalize_step(step, tmp_path, logging.getLogger("t"), 1)


@pytest.mark.parametrize("value", MALFORMED)
def test_self_correction_with_malformed_verification_is_one_failed_attempt(
    tmp_path, monkeypatch, value
):
    calls, logs = [], []

    async def execute_task(prompt, **_kwargs):
        calls.append(prompt)
        step = {"commands": ["python -m pytest -q"], "verification": value}
        return {"status": "completed", "output": json.dumps(step)}

    monkeypatch.setattr(
        step_support, "render_adapted_runtime_prompt", lambda *a, **k: "repair"
    )
    repaired = step_support.repair_step_commands_with_self_correction(
        runtime_service=SimpleNamespace(execute_task=execute_task),
        db=None,
        session_id=1,
        task_id=1,
        session_instance_id=None,
        task_prompt="t",
        step={"description": "d", "commands": []},
        step_index=0,
        project_dir=tmp_path,
        prior_results_summary="",
        project_context="",
        logger_obj=logging.getLogger("t"),
        extract_structured_text=str,
        normalize_step=normalize_step,
        record_live_log=lambda *args, **_kwargs: logs.append(args[4]),
    )
    assert repaired is None
    assert len(calls) == 1
    assert any("self-correction refused" in text for text in logs)


# --- Compact repair: the command contract is never silently left out -------------


def _dispatch_repair(monkeypatch, root, guidance):
    sent = []

    async def capture(prompt, **_kwargs):
        sent.append(prompt)
        return {"status": "completed", "output": "[]"}

    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", None)
    PlannerService.repair_output(
        SimpleNamespace(invoke_prompt=capture),
        "Change the total in shop/cart.py",
        json.dumps([{"description": "Change", "commands": ["rg --files"]}]),
        root,
        120,
        logging.getLogger("t"),
        lambda *a, **k: None,
        reason="missing required field",
        rejection_reasons=["missing required field"],
        guidance_block=guidance,
    )
    return sent


def test_floor_repair_carries_the_contract_or_is_not_sent(monkeypatch, tmp_path):
    (prompt,) = _dispatch_repair(monkeypatch, tmp_path, "")
    assert prompt.startswith("## EXECUTION CAPABILITY CONTRACT")
    assert repair_prompts.render_repair_verification_contract() in prompt
    assert len(prompt) <= repair_prompts.REPAIR_PROMPT_MAX_CHARS

    source = "## CURRENT SOURCE MATERIALIZATION\n" + "value = 1\n" * 700
    with pytest.raises(PlanningRepairBudgetExceeded):
        _dispatch_repair(monkeypatch, tmp_path, source)


# --- Evaluator PASS releases only a completely evidenced candidate ---------------


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        ("complete", None),
        ("truncated", "evaluator_candidate_evidence_incomplete"),
        ("missing_file", "evaluator_candidate_evidence_incomplete"),
        ("unavailable", "evaluator_candidate_evidence_incomplete"),
    ],
)
def test_evaluator_pass_needs_the_whole_candidate(
    tmp_path, monkeypatch, evidence, reason
):
    """The workspace policy here is ``auto_publish_all``."""

    candidate = tmp_path / "candidate"
    candidate.mkdir()
    if evidence != "missing_file":
        lines = 4000 if evidence == "truncated" else 1
        (candidate / "new.py").write_text("value = 1\n" * lines)
    ctx = _make_ctx(tmp_path)
    ctx.task_execution_id = 42
    ctx.runs_in_canonical_baseline = True
    ctx.runtime_workspace_used = True
    ctx.planner_contract = _completion_registered_contract()
    ctx.task_service.persist_task_execution_change_set.return_value = {
        "artifact_path": None if evidence == "unavailable" else str(candidate),
        "added_files": ["new.py"],
        "changed_count": 1,
        "warning_flags": [],
    }
    ctx.task_service.change_set_review_decision.side_effect = decide_change_set_review
    ctx.task_service.promote_change_set_into_baseline.return_value = {
        "files_copied": 1,
        "auto_publish_skipped": False,
    }
    verdict = _make_validation_verdict(status="accepted", accepted=True)
    _patch_coordinator_delegates(monkeypatch, validation_verdict=verdict)
    monkeypatch.setattr(
        completion_flow.ValidatorService,
        "validate_baseline_publish",
        lambda **_kwargs: verdict,
    )
    with patch(
        "app.services.human_guidance.post_write_checker.run_post_write_check_if_enabled",
        _NOOP_FN,
    ):
        result = CompletionCoordinator().complete_task(
            ctx=ctx,
            write_project_state_snapshot_fn=_NOOP_FN,
            save_orchestration_checkpoint_fn=_NOOP_FN,
        )

    assert result["status"] == "completed"
    promoted = ctx.task_service.promote_change_set_into_baseline.called
    assert promoted is (reason is None)
    # The candidate itself is retained either way.
    ctx.task_service.persist_task_execution_change_set.assert_called_once()
    if reason:
        logged = [str(call) for call in ctx.emit_live.call_args_list]
        assert any("did not pass the complete candidate" in text for text in logged)
