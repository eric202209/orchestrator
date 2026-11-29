"""P44-EVAL-01-R2: offline Discovery and first-pass Planning prompts for E1-E5.

Renders the production Planning prompts (full, minimal, ultra-minimal) the
way ``planning_flow`` composes them (assemble -> profile -> execution
capability contract), over each frozen baseline and Task text, with the
existing CORE-01-R1/CORE-02 builders. Not byte-exact wire bodies: the live
prompt also carries the Discovery reply in ``project_context``, which only a
provider call produces. Without that reply the Planner materializes only
the files the Task text names, so each defect file's availability is checked
where the canonical path offers it: the read-only Discovery orientation (one
read/search action before Planning). Uses the local frozen evidence; skips
without it.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
from types import SimpleNamespace

import pytest

from app.services.agents.agent_backends import get_backend_descriptor
from app.services.orchestration.context.assembly import assemble_planning_prompt
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    build_discovery_prompt,
)
from app.services.orchestration.planning.repository_orientation import (
    derive_repository_orientation,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    _has_explicit_new_test_writing_intent,
)
from app.tests import test_p43_product23b_trusted_controls as c23b
from app.tests.test_p44_core01_r1_route_faithful_planning_prompt import (
    UNSUPPORTED_IN_C2,
)
from scripts.maintenance import p43_c2_trusted_submitter as submitter

EVIDENCE = c23b.EVIDENCE
CASES = ("E1", "E2", "E3", "E4", "E5")
# The file holding each defect (or the feature's home): it must be readable
# by the Planner from the provided source context.
DEFECT_FILES = {
    "E1": "durationfmt/parse.py",
    "E2": "invoicecalc/money.py",
    "E3": "tablekit/columns.py",
    "E4": "chunker/core.py",
    "E5": "cfgmerge/merge.py",
}
CONTEXT_TOKENS = 32768
CHARS_PER_TOKEN = 3  # conservative estimate, as in the relay envelope


@pytest.fixture
def c2_mode(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")


def _case_dir(case_id: str) -> Path:
    case_dir = EVIDENCE / submitter.frozen_case(case_id).directory
    if not (case_dir / "manifest.json").is_file():
        pytest.skip("frozen P44-EVAL evidence is not present (docs/ is local)")
    return case_dir


def render(case_id: str, workspace: Path) -> dict[str, str]:
    case_dir = _case_dir(case_id)
    shutil.copytree(case_dir / "baseline", workspace)
    task = (case_dir / "task.txt").read_text(encoding="utf-8")
    files = [p for p in workspace.rglob("*.py") if p.is_file()]
    runtime = SimpleNamespace(
        backend_descriptor=get_backend_descriptor("openai_chat_completions")
    )
    materialization = materialize_planner_source_context(
        workspace, task_description=task, workspace_identity=workspace
    )
    state = SimpleNamespace(
        project_dir=str(workspace),
        project_workspace_path=str(workspace),
        project_context="",
        phase_history=[],
        validation_history=[],
        session_id=None,
        task_id=None,
        project_name=f"p44-eval-{case_id.lower()}-model",
    )
    ctx = SimpleNamespace(
        orchestration_state=state,
        db=None,
        execution_profile="full_lifecycle",
        prompt=task,
        workflow_profile="default",
        planning_adaptation_profile="openclaw_default",
        planner_source_materialization=materialization,
        read_only_observation=None,
    )

    def with_contract(prompt: str) -> str:
        return PlannerService.include_execution_capability_contract(
            prompt, runtime_service=runtime, project_dir=workspace
        )

    kwargs = {
        "project_dir": workspace,
        "prompt_profile": "local_qwen_json_array",
        "workspace_has_existing_files": True,
        "source_materialization": materialization,
    }
    counts = {
        "has_existing_files": True,
        "file_count": len(files),
        "source_file_count": len(files),
    }
    full = PlannerService.apply_prompt_profile(
        assemble_planning_prompt(ctx, counts), "local_qwen_json_array"
    )
    orientation = derive_repository_orientation(
        workspace, task, include_import_neighbors=True, non_git_workspace_fallback=True
    )
    return {
        "discovery": build_discovery_prompt(task, "", orientation),
        "full": with_contract(full),
        "minimal": with_contract(
            PlannerService.build_minimal_planning_prompt(task, **kwargs)
        ),
        "ultra": with_contract(
            PlannerService.build_ultra_minimal_planning_prompt(task, **kwargs)
        ),
    }


def _distinctive_lines(paths, exclude: str) -> set[str]:
    lines = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if (
                len(line) >= submitter.CONTAMINATION_MIN_LINE_CHARS
                and line not in exclude
            ):
                lines.add(line)
    return lines


def summarize(case_id: str, workspace: Path) -> dict:
    prompts = render(case_id, workspace)
    case_dir = _case_dir(case_id)
    baseline_text = "\n".join(
        p.read_text(encoding="utf-8") for p in (case_dir / "baseline").rglob("*.py")
    ) + (case_dir / "task.txt").read_text(encoding="utf-8")
    secret = _distinctive_lines(
        [
            *(case_dir / "hidden").rglob("*.py"),
            *(case_dir / "controls").rglob("files/**/*.py"),
        ],
        baseline_text,
    )
    task = (case_dir / "task.txt").read_text(encoding="utf-8")
    out = {
        "task_requires_new_tests": _has_explicit_new_test_writing_intent(task),
        "prompts": {},
    }
    out["discovery_offers_defect_file"] = DEFECT_FILES[case_id] in prompts["discovery"]
    for name, prompt in prompts.items():
        if name == "discovery":
            out["prompts"][name] = {
                "sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "chars": len(prompt),
                "contaminating_lines": sorted(
                    line for line in secret if line in prompt
                ),
                "unsupported_c2_guidance": [
                    u for u in UNSUPPORTED_IN_C2 if u in prompt
                ],
            }
            continue
        out["prompts"][name] = {
            "sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "chars": len(prompt),
            "estimated_tokens": -(-len(prompt) // CHARS_PER_TOKEN),
            "required_test_work": "Required test work (" in prompt,
            "contract_first": prompt.startswith("## EXECUTION CAPABILITY CONTRACT"),
            "unsupported_c2_guidance": [u for u in UNSUPPORTED_IN_C2 if u in prompt],
            "defect_file_materialized_without_discovery": bool(
                re.search(
                    rf"^### {re.escape(DEFECT_FILES[case_id])}\n", prompt, flags=re.M
                )
            ),
            "contaminating_lines": sorted(line for line in secret if line in prompt),
        }
    return out


@pytest.mark.parametrize("case_id", CASES)
def test_first_pass_planning_prompts_are_valid_experiment_inputs(
    c2_mode, tmp_path, case_id
):
    summary = summarize(case_id, tmp_path / "ws")
    requires = case_id != "E5"
    assert summary["task_requires_new_tests"] is requires
    discovery = summary["prompts"].pop("discovery")
    assert (
        discovery["contaminating_lines"] == []
        and discovery["unsupported_c2_guidance"] == []
    )
    # The defect's file is offered to the read-only Discovery turn.
    assert summary["discovery_offers_defect_file"], summary
    for name, row in summary["prompts"].items():
        assert row["contract_first"], name
        assert row["unsupported_c2_guidance"] == [], name
        # CORE-02: recognised for E1-E4, never invented for E5.
        assert row["required_test_work"] is requires, name
        assert row["contaminating_lines"] == [], name
        assert row["estimated_tokens"] < CONTEXT_TOKENS - 2048, name


if (
    __name__ == "__main__"
):  # evidence dump: python -m app.tests.test_p44_eval01_r2_planning_prompts OUT
    import os
    import sys
    import tempfile

    os.environ["WORKER_ISOLATION_MODE"] = "disposable"
    os.environ["WORKER_BRIDGE_MODE"] = "c2b-sandbox"
    with tempfile.TemporaryDirectory() as tmp:
        result = {case_id: summarize(case_id, Path(tmp) / case_id) for case_id in CASES}
    Path(sys.argv[1]).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
