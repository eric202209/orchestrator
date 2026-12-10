"""P44-CORE-04 — bounded source-grounding recovery.

The retained EVAL-04 shape observed one implementation file and then sent the
model's Plan directly to Validator.  The canonical Planning path has an
existing post-Plan grounding seam which may independently read an explicit
existing mutation target.  These tests replay both sides without a provider.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.orchestration.phases.post_plan_source_grounding import (
    POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    POST_PLAN_GROUNDING_MISSING,
    POST_PLAN_GROUNDING_PATH_REJECTED,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.phases.planning_support import (
    MAX_PLANNING_RETRIES,
    repair_context_requires_source_materialization,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
    render_repair_source_materialization,
)
from app.services.orchestration.validation.validator import ValidatorService


IMPLEMENTATION_PATH = "clockfmt/format.py"
TEST_PATH = "tests/test_format.py"

IMPLEMENTATION_SOURCE = """def format_duration(seconds):
    minutes, remainder = divmod(seconds, 60)
    if minutes:
        return f\"{minutes}m {remainder}s\"
    return f\"{remainder}s\"
"""

TEST_SOURCE = """from clockfmt.format import format_duration


def test_whole_minute_has_no_zero_seconds():
    assert format_duration(60) == \"1m\"
"""

TASK = (
    "Correct clockfmt duration formatting for whole minutes while preserving "
    "the public import path, and add a focused regression test."
)

# The retained report preserves the raw Discovery response and the normalized
# Plan.  The standalone raw Planning response was not retained as a file, so
# this is the report-faithful raw shape: its missing step_number fields and
# test intent are the facts needed to replay canonical sanitization.
RETAINED_PLAN_SHAPE = [
    {
        "description": "Replace the whole-minute formatting branch.",
        "commands": [],
        "verification": "python3 -m pytest -q tests/test_format.py",
        "rollback": None,
        "expected_files": [IMPLEMENTATION_PATH],
        "ops": [
            {
                "op": "replace_in_file",
                "path": IMPLEMENTATION_PATH,
                "old": 'return f"{minutes}m {remainder}s"',
                "new": 'return f"{minutes}m"',
            }
        ],
    },
    {
        "description": "Append the focused whole-minute regression test.",
        "commands": [],
        "verification": "python3 -m pytest -q tests/test_format.py",
        "rollback": None,
        "expected_files": [TEST_PATH],
        "ops": [{"op": "append_file", "path": TEST_PATH, "content": TEST_SOURCE}],
    },
]


def _workspace(root: Path) -> Path:
    root = root.resolve()
    (root / "clockfmt").mkdir()
    (root / "tests").mkdir()
    (root / "clockfmt/__init__.py").write_text("", encoding="utf-8")
    (root / IMPLEMENTATION_PATH).write_text(IMPLEMENTATION_SOURCE, encoding="utf-8")
    (root / TEST_PATH).write_text(TEST_SOURCE, encoding="utf-8")
    return root


def _normalized_plan() -> list[dict]:
    return PlannerService.sanitize_common_plan_issues(
        json.loads(json.dumps(RETAINED_PLAN_SHAPE)), TASK
    )


def _discovery_materialization(
    root: Path, *, maximum_files: int = 25, maximum_bytes_per_file: int = 2000
):
    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": IMPLEMENTATION_PATH})
        ),
    )
    return materialize_observation_source_context(
        project_dir=root,
        prompt=TASK,
        planner_contract=None,
        observation=observation,
        materialize=lambda project_dir, **kwargs: materialize_planner_source_context(
            project_dir,
            maximum_files=maximum_files,
            maximum_bytes_per_file=maximum_bytes_per_file,
            **kwargs,
        ),
        source_cache={},
    )


def _validate(plan: list[dict], root: Path, materialization):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=materialization,
    )


def test_retained_clockfmt_shape_reproduces_entering_missing_source_rejection(
    tmp_path,
):
    root = _workspace(tmp_path)
    plan = _normalized_plan()
    initial = _discovery_materialization(root)

    assert plan[0]["step_number"] == 1
    assert plan[1]["step_number"] == 2
    assert IMPLEMENTATION_PATH in initial.file_map()
    assert not initial.file_map()[IMPLEMENTATION_PATH].expected
    assert TEST_PATH not in initial.file_map()

    verdict = _validate(plan, root, initial)

    assert not verdict.accepted
    assert "missing_source_materialization" in verdict.reasons[0]
    assert verdict.details["missing_source_materialization"] == [
        f"step 2 op 1 ({TEST_PATH})"
    ]


def test_canonical_post_plan_grounding_reads_existing_test_target(tmp_path):
    root = _workspace(tmp_path)
    initial = _discovery_materialization(root)

    grounded = ground_post_plan_source_materialization(
        _normalized_plan(),
        project_dir=root,
        source_materialization=initial,
    )

    assert grounded.ok, grounded.to_dict()
    assert grounded.grounded_paths == (TEST_PATH,)
    record = grounded.materialization.file_map()[TEST_PATH]
    assert record.content == TEST_SOURCE
    assert record.planning_visible is False
    assert record.creation_authorized is False


def test_grounded_clockfmt_plan_passes_existing_validator_admission(tmp_path):
    root = _workspace(tmp_path)
    initial = _discovery_materialization(root)
    grounded = ground_post_plan_source_materialization(
        _normalized_plan(), project_dir=root, source_materialization=initial
    )

    verdict = _validate(_normalized_plan(), root, grounded.materialization)

    assert verdict.accepted, verdict.reasons


def test_repair_context_receives_reacquired_test_source(tmp_path):
    root = _workspace(tmp_path)
    initial = _discovery_materialization(root)
    grounded = ground_post_plan_source_materialization(
        _normalized_plan(), project_dir=root, source_materialization=initial
    )

    repair_context = render_repair_source_materialization(
        grounded.materialization, rejected_paths=[TEST_PATH]
    )

    assert f"### {TEST_PATH}" in repair_context
    assert TEST_SOURCE in repair_context


def test_path_outside_workspace_is_rejected_without_source_refresh(tmp_path):
    root = _workspace(tmp_path)
    plan = _normalized_plan()
    plan[1]["ops"][0]["path"] = "../outside.py"
    plan[1]["expected_files"] = ["../outside.py"]

    result = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_discovery_materialization(root)
    )

    assert result.failure_code == POST_PLAN_GROUNDING_PATH_REJECTED
    assert result.materialization is None


def test_nonexistent_existing_test_target_has_no_implicit_authority(tmp_path):
    root = _workspace(tmp_path)
    plan = _normalized_plan()
    plan[1]["ops"][0]["path"] = "tests/test_new.py"
    plan[1]["expected_files"] = ["tests/test_new.py"]

    result = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_discovery_materialization(root)
    )

    assert result.failure_code == POST_PLAN_GROUNDING_MISSING
    assert "tests/test_new.py" not in result.materialization.file_map()


def test_existing_source_file_and_total_record_budget_still_fail_closed(tmp_path):
    root = _workspace(tmp_path)
    initial = _discovery_materialization(root, maximum_files=1)

    result = ground_post_plan_source_materialization(
        _normalized_plan(), project_dir=root, source_materialization=initial
    )

    assert result.failure_code == POST_PLAN_GROUNDING_CAPACITY_EXCEEDED


def test_per_file_truncation_does_not_become_complete_test_evidence(tmp_path):
    root = _workspace(tmp_path)
    (root / TEST_PATH).write_text(TEST_SOURCE + ("# filler\n" * 500), encoding="utf-8")
    initial = _discovery_materialization(root, maximum_bytes_per_file=2000)

    result = ground_post_plan_source_materialization(
        _normalized_plan(), project_dir=root, source_materialization=initial
    )

    # P47-CORE-24: an append-only target is admitted on Engine-observed
    # identity, but its truncated record never becomes complete or visible.
    assert result.ok
    record = result.materialization.file_map()[TEST_PATH]
    assert record.truncated and not record.planning_visible
    assert record.full_source_bytes == len((root / TEST_PATH).read_bytes())

    replace_plan = _normalized_plan()
    replace_plan[1]["ops"] = [
        {"op": "replace_in_file", "path": TEST_PATH, "old": "# filler", "new": "#"}
    ]
    result = ground_post_plan_source_materialization(
        replace_plan, project_dir=root, source_materialization=initial
    )

    assert result.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    assert result.failure_path == TEST_PATH


def test_unrelated_rejection_does_not_request_source_materialization(tmp_path):
    root = _workspace(tmp_path)
    initial = _discovery_materialization(root)
    inspection_only = [
        {
            "step_number": 1,
            "description": "Run the existing focused test.",
            "commands": ["python3 -m pytest -q tests/test_format.py"],
            "verification": None,
            "rollback": None,
            "expected_files": [],
            "ops": [],
        }
    ]

    result = ground_post_plan_source_materialization(
        inspection_only, project_dir=root, source_materialization=initial
    )

    assert result.ok
    assert result.grounded_paths == ()
    assert TEST_PATH not in result.materialization.file_map()
    assert not repair_context_requires_source_materialization(
        execution_profile="full_lifecycle",
        reason="missing_verification_command",
        rejection_reasons=["validator_issue: missing_verification_command"],
    )


def test_repair_budget_and_non_source_tasks_remain_unchanged(tmp_path):
    root = _workspace(tmp_path)
    initial = materialize_planner_source_context(
        root, task_description="Inspect the existing formatter.", supporting_paths=()
    )
    inspection_only = [
        {
            "step_number": 1,
            "description": "Inspect the formatter.",
            "commands": [],
            "verification": "python3 -m pytest -q tests/test_format.py",
            "rollback": None,
            "expected_files": [],
            "ops": [],
        }
    ]
    result = ground_post_plan_source_materialization(
        inspection_only, project_dir=root, source_materialization=initial
    )

    assert result.ok
    assert result.materialization is initial
    assert MAX_PLANNING_RETRIES == 3
    assert not repair_context_requires_source_materialization(
        execution_profile="full_lifecycle", reason="unrelated_validator_rejection"
    )
