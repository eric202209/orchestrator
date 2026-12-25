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

import pytest

from app.services.agents.providers.openai_chat_adapter import (
    _extract_chat_completion_content,
)
from app.services.orchestration.phases.completion_flow import _evaluator_pass_stated
from app.services.orchestration.phases.plan_target_refinement import (
    admit_repair_rendered_sources,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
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


NEW_RENDER = '"""Label rendering."""\n\n\ndef render(code, weight):\n    return f"{code} {weight}"\n'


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


# --- 2. Prompt-time ARTIFACT_ONLY authority ---------------------------------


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
