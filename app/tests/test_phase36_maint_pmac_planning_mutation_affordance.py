"""PHASE36-MAINT PMAC — Planning-visible mutation affordance vs admission authority.

REENTRY-7 told Planning "Legacy replace_in_file is unavailable" for an observed,
truncated, non-expected ``router.py`` whose exact defect text was in the read-only
observation, while admission (Phase 32H-1, 33C-3 APA, DGM1, GR5) accepts that
narrow edit after version-fenced full-file verification.  The affordance now
offers legacy old/new for any existing record Planning was given source for in
semantic scope (``expected`` or an observed path), truncated or not.  These cases
pin that the affordance changed and that no authority did.  No provider is called.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.phases.post_plan_source_grounding import (
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    POST_PLAN_GROUNDING_MISSING,
    POST_PLAN_GROUNDING_PATH_REJECTED,
    POST_PLAN_GROUNDING_SYMLINK,
    POST_PLAN_GROUNDING_VERSION_STALE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_phase36_maint_gr4_long_file_grounding_continuation import (
    NARROW_OLD,
    ROUTER,
    TARGET,
    TASK,
    VERIFY,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

GR2_CODE = "existing_file_rewrite_requires_complete_planning_source"
NEW_TEXT = NARROW_OLD.replace('    prefix="/permissions",\n', "")
SMALL = "app/small.py"
SMALL_SOURCE = '"""Small module."""\n\nVALUE = 1\n'
PERMISSIONS = "app/api/v1/endpoints/permissions.py"
DESTRUCTIVE_PLAN = [
    {
        "step_number": 1,
        "description": "Fix the doubled permissions route.",
        "commands": [],
        "verification": VERIFY,
        "expected_files": [PERMISSIONS],
        "ops": [
            {
                "op": "write_file",
                "path": PERMISSIONS,
                "content": 'router = APIRouter()\n\n@router.get("/pending")\n',
            }
        ],
    }
]


def _workspace(root: Path) -> Path:
    root = root.resolve()
    (root / "app/api/v1/endpoints").mkdir(parents=True)
    (root / TARGET).write_text(ROUTER, encoding="utf-8")
    (root / PERMISSIONS).write_text("# permissions\n" * 400, encoding="utf-8")
    (root / SMALL).write_text(SMALL_SOURCE, encoding="utf-8")
    return root


def _reentry7(root: Path):
    from app.tests.test_phase36_maint_gr5_planning_visible_narrow_mutation_authority import (
        _observed,
        _read_observation,
    )

    observation = _read_observation(root)
    return observation, _observed(root, observation)


def _plan(*ops: dict, expected=(TARGET,), description="Apply the route repair."):
    return [
        {
            "step_number": 1,
            "description": description,
            "commands": [],
            "verification": VERIFY,
            "rollback": None,
            "expected_files": list(expected),
            "ops": list(ops),
        }
    ]


def _replace(path=TARGET, old=NARROW_OLD, new=NEW_TEXT) -> dict:
    return {"op": "replace_in_file", "path": path, "old": old, "new": new}


def _admit(root: Path, plan, materialization):
    grounding = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=materialization
    )
    if not grounding.ok:
        return grounding, None
    verdict = ValidatorService().validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=grounding.materialization,
    )
    return grounding, verdict


def test_stale_missing_and_ambiguous_old_fail_closed(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _reentry7(root)
    missing = NARROW_OLD.replace("/permissions", "/permission")
    grounding, verdict = _admit(root, _plan(_replace(old=missing)), materialization)
    # P47-CORE-14: an ``old`` absent from a target whose complete source was
    # not shown is the GR13 Plan-target class at grounding (one repair with
    # the target's source, then terminal); it is never admitted.
    assert not grounding.ok and verdict is None
    assert grounding.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    assert grounding.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE

    duplicate = "    dependencies=[Depends(get_current_active_user)],\n"
    assert ROUTER.count(duplicate) > 1
    plan = _plan(_replace(old=duplicate, new="    dependencies=[],\n"))
    grounding, verdict = _admit(root, plan, materialization)
    assert verdict.accepted
    result = ExecutorService.execute_file_ops(
        root,
        plan[0]["ops"],
        accepted_path_authority=accepted_path_authority_from_verdict(verdict),
    )
    assert result["success"] is False and "ambiguous" in result["output"]
    assert (root / TARGET).read_text(encoding="utf-8") == ROUTER

    (root / TARGET).write_text(ROUTER + "\n# changed\n", encoding="utf-8")
    grounding, _ = _admit(root, _plan(_replace()), materialization)
    assert grounding.failure_code == POST_PLAN_GROUNDING_VERSION_STALE


def test_path_policy_denials_are_unchanged(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _reentry7(root)
    os.symlink(root / TARGET, root / "app/api/v1/link.py")
    for path, code in (
        ("../outside.py", POST_PLAN_GROUNDING_PATH_REJECTED),
        ("app/api/v1/link.py", POST_PLAN_GROUNDING_SYMLINK),
        ("app/api/v1/absent.py", POST_PLAN_GROUNDING_MISSING),
    ):
        grounding, _ = _admit(
            root, _plan(_replace(path=path), expected=[path]), materialization
        )
        assert grounding.failure_code == code, path


def test_whole_file_rewrites_stay_blocked(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _reentry7(root)
    rewrite = _plan(
        {"op": "write_file", "path": TARGET, "content": "api_router = None\n"},
        description="Rewrite and replace the router file.",
    )
    grounding, verdict = _admit(root, rewrite, materialization)
    assert grounding.ok and not verdict.accepted
    assert any(GR2_CODE in str(reason) for reason in verdict.reasons)

    # The REENTRY-6/7 destructive permissions.py rewrite and a narrow edit of
    # the same unmaterialized long file both remain ungroundable (GR13 class).
    for plan in (
        DESTRUCTIVE_PLAN,
        _plan(_replace(PERMISSIONS, "# permissions\n", "#\n"), expected=[PERMISSIONS]),
    ):
        grounding, _ = _admit(root, plan, materialization)
        assert grounding.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
        assert grounding.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE


def test_new_file_creation_is_unaffected(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _reentry7(root)
    path = "app/api/v1/route_paths.py"
    plan = _plan(
        {"op": "write_file", "path": path, "content": 'PENDING = "/pending"\n'},
        expected=[path],
    )
    grounding, verdict = _admit(root, plan, materialization)
    assert grounding.ok and verdict.accepted, verdict.reasons
