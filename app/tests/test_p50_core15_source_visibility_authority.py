"""P50-CORE-15 provider-free regressions.

1. Planning Repair source visibility: a hidden post-Plan record becomes
   Planning-visible for the repaired Plan only when the final repair request
   carried it complete (``admit_repair_rendered_sources``); GR2 is unchanged.
2. Prompt-time ``ARTIFACT_ONLY`` needs an artifact path or the Task's explicit
   negation of source work, not artifact vocabulary alone.
3. Evaluator PASS comes only from the final answer, never from reasoning.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.agents.providers.openai_chat_adapter import (
    _extract_chat_completion_content,
)
from app.services.orchestration.phases import planning_support
from app.services.orchestration.phases.completion_flow import _evaluator_pass_stated
from app.services.orchestration.phases.plan_target_refinement import (
    admit_repair_rendered_sources,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.planner import (
    PlannerService,
    _repair_source_evidence,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
    render_planner_source_materialization,
    render_repair_source_materialization,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    planning_bootstrap_task_type,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_phase36_maint_evps_evaluator_review_publication_safety import (
    _CapturingRuntime,
    _run,
)

GR2 = "existing_file_rewrite_requires_complete_planning_source"
TASK = "Shipping labels must print the carrier code before the parcel weight."
SEEN = "labels/layout.py"
TARGET = "labels/render.py"
OTHER = "labels/carrier.py"
RENDER = '"""Label rendering."""\n\n\ndef render(code, weight):\n    return f"{weight} {code}"\n'
CARRIER = '"""Carrier codes."""\n\nCODES = {"ups": "U", "dhl": "D"}\n'
LAYOUT = '"""Label layout."""\n\nWIDTH = 40\n'
VERIFY = "python -m pytest -q tests"


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / "labels").mkdir()
    (root / "tests").mkdir()
    (root / SEEN).write_text(LAYOUT, encoding="utf-8")
    (root / TARGET).write_text(RENDER, encoding="utf-8")
    (root / OTHER).write_text(CARRIER, encoding="utf-8")
    (root / "tests/test_render.py").write_text(
        "from labels.carrier import CODES\nfrom labels.render import render\n\n\n"
        "def test_render():\n    assert render(CODES['ups'], 2)\n",
        encoding="utf-8",
    )
    return root


def _write(path: str, content: str) -> dict:
    return {"op": "write_file", "path": path, "content": content}


def _plan(*ops: dict) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Print the carrier code first.",
            "commands": [],
            "verification": VERIFY,
            "rollback": None,
            "expected_files": sorted({op["path"] for op in ops}),
            "ops": list(ops),
        }
    ]


def _validate(root: Path, plan, materialization):
    return ValidatorService().validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=materialization,
    )


def _gr2(verdict) -> dict[str, str]:
    return {
        item["path"]: item["reason"]
        for item in (verdict.details or {}).get(
            "existing_file_rewrite_without_full_source", []
        )
    }


def _grounded(root: Path, plan):
    """Initial Planning saw only SEEN; the Plan names unseen targets."""

    full = materialize_planner_source_context(
        root, task_description=TASK, expected_paths=[SEEN]
    )
    seen = full.file_map()[SEEN]
    initial = replace(
        full, files=(seen,), materialized_source_bytes=seen.included_source_bytes
    )
    assert TARGET not in initial.file_map() and OTHER not in initial.file_map()
    grounding = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=initial
    )
    assert grounding.ok, grounding.to_dict()
    return grounding.materialization


def _evidence(prompt: str, materialization) -> dict:
    return _repair_source_evidence(
        prompt,
        entering_materialization=materialization,
        builder_metadata={},
        read_only_observation=None,
    )


NEW_RENDER = '"""Label rendering."""\n\n\ndef render(code, weight):\n    return f"{code} {weight}"\n'
NEW_CARRIER = '"""Carrier codes."""\n\nCODES = {"ups": "U", "dhl": "D", "fedex": "F"}\n'


# --- 1. Planning Repair source visibility -----------------------------------


def test_a_initial_unseen_whole_file_rewrite_stays_refused(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    assert grounded.file_map()[TARGET].planning_visible is False

    verdict = _validate(root, plan, grounded)

    assert not verdict.accepted
    assert any(GR2 in str(reason) for reason in verdict.reasons)
    assert _gr2(verdict) == {TARGET: "source_not_visible_to_planning"}


def test_b_complete_source_rendered_to_repair_is_recognized(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    prompt = "Repair the plan.\n\n" + render_repair_source_materialization(grounded)
    evidence = _evidence(prompt, grounded)

    admitted_materialization, admitted = admit_repair_rendered_sources(
        grounded, evidence
    )

    assert admitted == [TARGET]
    record = admitted_materialization.file_map()[TARGET]
    assert record.planning_visible is True
    assert record.content_hash == grounded.file_map()[TARGET].content_hash
    verdict = _validate(root, plan, admitted_materialization)
    assert _gr2(verdict) == {}
    assert verdict.accepted, verdict.reasons


def test_c_hidden_source_not_rendered_stays_insufficient(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    shown_without_target = replace(
        grounded,
        files=tuple(i for i in grounded.files if i.relative_path != TARGET),
    )
    prompt = render_repair_source_materialization(shown_without_target)
    assert f"### {TARGET}" not in prompt

    same, admitted = admit_repair_rendered_sources(
        grounded, _evidence(prompt, grounded)
    )

    assert admitted == [] and same is grounded
    assert _gr2(_validate(root, plan, same)) == {
        TARGET: "source_not_visible_to_planning"
    }


def test_d_reduced_excerpt_does_not_gain_visibility(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    record = grounded.file_map()[TARGET]
    excerpt = record.content.splitlines(keepends=True)[0]
    prompt = (
        f"### {TARGET}\nstatus: {record.status}\nexpected: true\ncontent:\n"
        f"{excerpt}\n## NEXT\n"
    )
    evidence = _evidence(prompt, grounded)
    rendering = {
        e["relative_path"]: e["provider_rendering"]
        for e in evidence["entering_materialization"]
    }
    assert rendering[TARGET] == "reduced_excerpt"

    _, admitted = admit_repair_rendered_sources(grounded, evidence)

    assert admitted == []


def test_d_truncated_hidden_record_is_not_admitted(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    truncated = replace(
        grounded,
        files=tuple(
            replace(i, truncated=True) if i.relative_path == TARGET else i
            for i in grounded.files
        ),
    )
    prompt = render_repair_source_materialization(truncated)

    _, admitted = admit_repair_rendered_sources(truncated, _evidence(prompt, truncated))

    assert admitted == []


def test_d_evidence_for_other_content_is_not_admitted(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    evidence = _evidence(render_repair_source_materialization(grounded), grounded)
    for entry in evidence["entering_materialization"]:
        if entry["relative_path"] == TARGET:
            entry["content_hash"] = "sha256:" + "0" * 64

    _, admitted = admit_repair_rendered_sources(grounded, evidence)

    assert admitted == []


def test_d_stale_source_after_admission_is_still_refused(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    admitted_materialization, admitted = admit_repair_rendered_sources(
        grounded, _evidence(render_repair_source_materialization(grounded), grounded)
    )
    assert admitted == [TARGET]
    (root / TARGET).write_text(RENDER + "# changed\n", encoding="utf-8")

    verdict = _validate(root, plan, admitted_materialization)

    assert not verdict.accepted
    assert TARGET in _gr2(verdict)
    assert _gr2(verdict)[TARGET] != "source_not_visible_to_planning"


def test_d_visible_source_bound_is_not_exceeded(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    tight = replace(
        grounded, maximum_total_source_bytes=grounded.materialized_source_bytes
    )

    _, admitted = admit_repair_rendered_sources(
        tight, _evidence(render_repair_source_materialization(tight), tight)
    )

    assert admitted == []


def test_e_original_visibility_is_not_rewritten(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    before = grounded.to_metadata()

    admitted_materialization, _ = admit_repair_rendered_sources(
        grounded, _evidence(render_repair_source_materialization(grounded), grounded)
    )

    assert grounded.to_metadata() == before
    assert grounded.file_map()[TARGET].planning_visible is False
    assert admitted_materialization is not grounded
    assert admitted_materialization.file_map()[SEEN] == grounded.file_map()[SEEN]
    moved = len(RENDER.encode())
    assert admitted_materialization.materialized_source_bytes == (
        grounded.materialized_source_bytes + moved
    )
    assert admitted_materialization.hidden_verification_source_bytes == (
        grounded.hidden_verification_source_bytes - moved
    )


def test_g_multiple_targets_keep_individual_identity(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER), _write(OTHER, NEW_CARRIER))
    grounded = _grounded(root, plan)
    only_target = replace(
        grounded,
        files=tuple(i for i in grounded.files if i.relative_path != OTHER),
    )
    evidence = _evidence(render_repair_source_materialization(only_target), grounded)

    admitted_materialization, admitted = admit_repair_rendered_sources(
        grounded, evidence
    )

    assert admitted == [TARGET]
    files = admitted_materialization.file_map()
    assert files[TARGET].planning_visible and not files[OTHER].planning_visible
    assert files[OTHER].content_hash == grounded.file_map()[OTHER].content_hash
    assert _gr2(_validate(root, plan, admitted_materialization)) == {
        OTHER: "source_not_visible_to_planning"
    }

    both, admitted_both = admit_repair_rendered_sources(
        grounded, _evidence(render_planner_source_materialization(grounded), grounded)
    )
    assert sorted(admitted_both) == sorted([TARGET, OTHER])
    assert _validate(root, plan, both).accepted


def test_h_regrounding_the_repaired_plan_keeps_admitted_records(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    admitted_materialization, _ = admit_repair_rendered_sources(
        grounded, _evidence(render_repair_source_materialization(grounded), grounded)
    )

    regrounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=admitted_materialization
    )

    assert regrounded.ok, regrounded.to_dict()
    assert regrounded.grounded_paths == ()
    assert regrounded.materialization.file_map()[TARGET].planning_visible is True


def test_h_invalid_inputs_change_nothing(tmp_path):
    root = _workspace(tmp_path)
    grounded = _grounded(root, _plan(_write(TARGET, NEW_RENDER)))

    assert admit_repair_rendered_sources(None, {}) == (None, [])
    assert admit_repair_rendered_sources(grounded, None) == (grounded, [])
    assert admit_repair_rendered_sources(
        grounded, {"entering_materialization": [1]}
    ) == (
        grounded,
        [],
    )


def test_funnel_admits_and_keeps_result_shape(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    plan = _plan(_write(TARGET, NEW_RENDER))
    grounded = _grounded(root, plan)
    evidence = _evidence(render_repair_source_materialization(grounded), grounded)
    seen = {}

    def fake_repair_output(**kwargs):
        seen["materialization"] = kwargs["source_materialization"]
        kwargs["repair_source_evidence_sink"]["evidence"] = evidence
        return {"status": "completed", "output": json.dumps(plan)}

    monkeypatch.setattr(PlannerService, "repair_output", fake_repair_output)
    monkeypatch.setattr(
        PlannerService, "planning_response_evidence_kwargs", lambda runtime: {}
    )
    events = []
    monkeypatch.setattr(
        planning_support,
        "emit_phase_event",
        lambda state, emit, **kw: events.append(kw),
    )
    ctx = SimpleNamespace(
        planner_source_materialization=grounded,
        planning_repair_evidence_seq=0,
        intent_mode="default",
        execution_profile="full_lifecycle",
        runtime_service=None,
        prompt=TASK,
        orchestration_state=SimpleNamespace(project_dir=str(root)),
        logger=None,
        emit_live=None,
        workflow_profile="default",
        workspace_has_existing_files=True,
        session_id=1,
        task_id=1,
        planner_contract=None,
        read_only_observation=None,
    )
    monkeypatch.setattr(planning_support, "_collect_repair_guidance", lambda c: "")
    monkeypatch.setattr(planning_support, "_planner_workspace_identity", lambda c: None)

    result = planning_support._repair_planning_output(
        ctx=ctx,
        planning_timeout_seconds=30,
        malformed_output="[]",
        reason=GR2,
    )

    assert result == {"status": "completed", "output": json.dumps(plan)}
    assert seen["materialization"] is grounded
    assert ctx.planner_source_materialization.file_map()[TARGET].planning_visible
    assert events and events[0]["details"] == {"repair_rendered_paths": [TARGET]}


def test_funnel_without_repair_evidence_changes_nothing(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    grounded = _grounded(root, _plan(_write(TARGET, NEW_RENDER)))
    monkeypatch.setattr(
        PlannerService, "repair_output", lambda **kw: {"status": "failed"}
    )
    monkeypatch.setattr(
        PlannerService, "planning_response_evidence_kwargs", lambda runtime: {}
    )
    monkeypatch.setattr(planning_support, "_collect_repair_guidance", lambda c: "")
    monkeypatch.setattr(planning_support, "_planner_workspace_identity", lambda c: None)
    ctx = SimpleNamespace(
        planner_source_materialization=grounded,
        planning_repair_evidence_seq=0,
        intent_mode="default",
        execution_profile="full_lifecycle",
        runtime_service=None,
        prompt=TASK,
        orchestration_state=SimpleNamespace(project_dir=str(root)),
        logger=None,
        emit_live=None,
        workflow_profile="default",
        workspace_has_existing_files=True,
        session_id=1,
        task_id=1,
        planner_contract=None,
        read_only_observation=None,
    )

    planning_support._repair_planning_output(
        ctx=ctx, planning_timeout_seconds=30, malformed_output="[]", reason=GR2
    )

    assert ctx.planner_source_materialization is grounded


# --- 2. Prompt-time ARTIFACT_ONLY authority ---------------------------------


@pytest.mark.parametrize(
    "task",
    [
        "The weekly report total is off by one when a week starts on Sunday; correct it.",
        "Fix the changelog summary generator so empty releases are skipped.",
        "Order exports drop the last row; the summary line must count every order.",
    ],
)
def test_i_source_work_with_artifact_words_is_not_artifact_only(task):
    assert planning_bootstrap_task_type(task).value != "ARTIFACT_ONLY"


def test_i_unknown_task_prompt_keeps_general_verification_contract(tmp_path):
    task = "The weekly report total is off by one when a week starts on Sunday; correct it."
    prompt = PlannerService.build_minimal_planning_prompt(task, tmp_path)

    assert "ARTIFACT-ONLY" not in prompt
    assert "Prefer a safe focused check of requested Task behavior" in prompt


@pytest.mark.parametrize(
    "task",
    [
        "Write the onboarding notes to docs/onboarding.md.",
        "Produce a release summary. This is documentation only; do not write code.",
    ],
)
def test_j_documentation_tasks_with_evidence_stay_artifact_only(task):
    assert planning_bootstrap_task_type(task).value == "ARTIFACT_ONLY"


def test_j_pathless_documentation_plan_remains_supported(
    tmp_path,
):
    task = "Write a project summary in README.md."
    plan = [
        {
            "step_number": 1,
            "description": "Write the project summary",
            "commands": [],
            "verification": "test -s README.md",
            "rollback": None,
            "expected_files": ["README.md"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "README.md",
                    "content": "# Project\n\nA summary of the project.\n",
                }
            ],
        }
    ]
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt=task,
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )

    assert verdict.accepted, verdict.reasons
    contract = verdict.details.get("task1_bootstrap_contract") or {}
    assert contract.get("bootstrap_task_type") in (None, "ARTIFACT_ONLY")


# --- 3. Evaluator verdict integrity -----------------------------------------

FORMAT = "SCORES:\ngoal=3/3\nregressions=2/2\nquality=2/2\nfiles=3/3\nTOTAL: 10/10\n"


@pytest.mark.parametrize(
    ("output", "verdict"),
    [
        (
            "<think>\nDraft:\nVERDICT: PASS\n</think>\n" + FORMAT + "NOTES: x\n",
            "UNKNOWN",
        ),
        ("<think>\nlooks fine\nVERDICT: PASS\nbut the regress", "UNKNOWN"),
        ("considering it\nVERDICT: PASS\n</think>\n\n", "UNKNOWN"),
        ("<THINK>\nVERDICT: PASS\n</THINK>\n", "UNKNOWN"),
        (FORMAT + "VERDICT: PASS\nNOTES: ok\n<think>\nVERDICT: PASS\n", "PASS"),
        (
            "<think>VERDICT: NEEDS_REVIEW</think>\n"
            + FORMAT
            + "VERDICT: PASS\nNOTES: ok\n",
            "NEEDS_REVIEW",
        ),
        (
            "<think>\nVERDICT: PASS\n</think>\n"
            + FORMAT
            + "VERDICT: NEEDS_REVIEW\nNOTES: x\n",
            "NEEDS_REVIEW",
        ),
        (FORMAT + "VERDICT: PASS\nVERDICT: PASS\nNOTES: twice\n", "UNKNOWN"),
        (FORMAT + "VERDICT: PASS\nVERDICT: FAIL\nNOTES: conflicting\n", "UNKNOWN"),
        ("", "UNKNOWN"),
        ("</think>", "UNKNOWN"),
        ("SCORES: 10/10 VERDICT: PASS NOTES: inline", "UNKNOWN"),
    ],
)
def test_k_reasoning_and_ambiguity_never_establish_pass(output, verdict):
    assert _run(_CapturingRuntime(output))["verdict"] == verdict


@pytest.mark.parametrize(
    ("output", "verdict"),
    [
        (FORMAT + "VERDICT: PASS\nNOTES: ok\n", "PASS"),
        (
            "<think>\nchecked the diff\n</think>\n"
            + FORMAT
            + "VERDICT: PASS\nNOTES: ok\n",
            "PASS",
        ),
        ("**VERDICT: PASS**\n", "PASS"),
        (FORMAT + "VERDICT: NEEDS_REVIEW\nNOTES: missing test\n", "NEEDS_REVIEW"),
    ],
)
def test_l_legitimate_final_verdicts_keep_authority(output, verdict):
    assert _run(_CapturingRuntime(output))["verdict"] == verdict


def test_k_provider_separated_reasoning_is_never_content():
    body = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "reasoning": "VERDICT: PASS",
                    "reasoning_content": "VERDICT: PASS",
                },
                "finish_reason": "length",
            }
        ]
    }
    content = _extract_chat_completion_content(body)

    assert content == ""
    assert _evaluator_pass_stated(content) is False
