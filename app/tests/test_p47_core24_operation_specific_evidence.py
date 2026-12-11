"""P47-CORE-24 — operation-specific evidence for existing-file appends.

An append preserves every existing byte, so it needs the Engine-observed
identity of the target (length, version, whole-file SHA-256), not its
complete body.  Accepted Path Authority must carry that whole-file identity,
because publication compares the grant with the whole baseline file.

Provider-free: production functions over isolated temporary workspaces.  The
historical more-itertools reproduction lives in the CORE-24 evidence probe;
these cases use a controlled equivalent fixture.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxSnapshotRejected,
    build_workspace_snapshot,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    POST_PLAN_GROUNDING_MISSING,
    POST_PLAN_GROUNDING_PATH_REJECTED,
    POST_PLAN_GROUNDING_PROTECTED,
    POST_PLAN_GROUNDING_SYMLINK,
    POST_PLAN_GROUNDING_VERSION_STALE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.source_materialization import (
    HINT_AUTHORITY_PLAN_OPERATION,
    HINT_TYPE_QUOTED_SNIPPET,
    SourceTargetHint,
    materialize_planner_source_context,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
    accepted_plan_identity,
    build_accepted_path_authority,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    PathAuthorityError,
    PathGrantError,
    declare,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.workspace.baseline_promotion_service import (
    BaselinePromotionService,
)

IMPL = "pkg/core.py"
TEST = "tests/test_core.py"
APPENDED = "\n\ndef test_added_case():\n    assert add(2, 3) == 5\n"
TASK = "Add a focused regression test for the add helper in pkg/core.py."


def _large_test_source(cases: int = 1500) -> str:
    header = "from pkg.core import add\n\n"
    return header + "".join(
        f"\ndef test_case_{index}():\n    assert add({index}, 1) == {index + 1}\n"
        for index in range(cases)
    )


def _workspace(tmp_path: Path, *, cases: int = 1500) -> Path:
    root = (tmp_path / "ws").resolve()
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("", encoding="utf-8")
    (root / IMPL).write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / TEST).write_text(_large_test_source(cases), encoding="utf-8")
    return root


def _append_plan(path: str = TEST, content: str = APPENDED) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Append the focused regression test.",
            "commands": [],
            "verification": f"python3 -m pytest -q {TEST}",
            "rollback": None,
            "expected_files": [path],
            "ops": [{"op": "append_file", "path": path, "content": content}],
        }
    ]


def _initial(root: Path):
    # Discovery saw only the implementation; the test file is Plan-named.
    return materialize_planner_source_context(
        root,
        task_description=TASK,
        planner_contract=None,
        expected_paths=[IMPL],
        supporting_paths=(),
    )


def _validate(plan, root: Path, materialization):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=materialization,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# A / K / H -----------------------------------------------------------------


def test_large_file_append_is_admitted_on_engine_identity_within_bounds(tmp_path):
    root = _workspace(tmp_path)
    initial = _initial(root)
    size = (root / TEST).stat().st_size
    assert size > initial.maximum_total_source_bytes
    assert size > initial.maximum_hidden_verification_source_bytes

    result = ground_post_plan_source_materialization(
        _append_plan(), project_dir=root, source_materialization=initial
    )

    assert result.ok, result.to_dict()
    assert result.grounded_paths == (TEST,)
    merged = result.materialization
    record = merged.file_map()[TEST]
    # Provenance: Engine-observed whole-file length, bounded hidden span only.
    assert record.full_source_bytes == size
    assert record.truncated and not record.planning_visible
    assert record.included_source_bytes < size
    # Bounds are unchanged and respected.
    assert merged.maximum_total_source_bytes == initial.maximum_total_source_bytes
    assert (
        merged.maximum_hidden_verification_source_bytes
        == initial.maximum_hidden_verification_source_bytes
    )
    assert (
        merged.hidden_verification_source_bytes
        <= merged.maximum_hidden_verification_source_bytes
    )
    assert merged.materialized_source_bytes == initial.materialized_source_bytes


# I --------------------------------------------------------------------------


def test_admitted_append_receives_one_whole_file_authority(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )

    verdict = _validate(plan, root, grounded.materialization).verdict

    assert verdict.status in {"accepted", "warning"}, verdict.reasons
    authority = accepted_path_authority_from_verdict(verdict)
    assert authority.accepted_plan_identity == accepted_plan_identity(plan)
    grant = authority.grant_for(declare(TEST))
    assert grant.grant_class is GrantClass.EXISTING_MUTABLE
    # Whole-file identity, not the hidden span's hash.
    assert grant.baseline_content_hash == _sha(root / TEST)
    assert grant.baseline_content_hash != (
        grounded.materialization.file_map()[TEST].content_hash
    )


def test_truncated_replace_target_authority_names_the_whole_file(tmp_path):
    root = _workspace(tmp_path)
    old = "assert add(700, 1) == 701"
    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        planner_contract=None,
        expected_paths=[TEST],
        supporting_paths=(),
        additional_target_hints=(
            SourceTargetHint(
                text=old,
                hint_type=HINT_TYPE_QUOTED_SNIPPET,
                authority=HINT_AUTHORITY_PLAN_OPERATION,
                target_path=TEST,
            ),
        ),
    )
    assert materialization.file_map()[TEST].truncated
    plan = _append_plan()
    plan[0]["ops"] = [
        {"op": "replace_in_file", "path": TEST, "old": old, "new": old + "  # ok"}
    ]

    verdict = _validate(plan, root, materialization).verdict

    assert verdict.status in {"accepted", "warning"}, verdict.reasons
    grant = accepted_path_authority_from_verdict(verdict).grant_for(declare(TEST))
    assert grant.baseline_content_hash == _sha(root / TEST)

    # The publication drift guard accepts the unchanged baseline file.
    baseline = tmp_path / "baseline"
    (baseline / "tests").mkdir(parents=True)
    (baseline / TEST).write_bytes((root / TEST).read_bytes())
    BaselinePromotionService(None)._preflight_target_baselines(
        baseline_dir=baseline,
        change_set={"modified_files": [TEST]},
        publication_authority={
            "_authority": accepted_path_authority_from_verdict(verdict)
        },
    )


def test_truncated_mutable_record_without_observed_identity_fails_closed(tmp_path):
    root = _workspace(tmp_path)
    grounded = ground_post_plan_source_materialization(
        _append_plan(), project_dir=root, source_materialization=_initial(root)
    )

    with pytest.raises(PathGrantError, match="existing_mutation_source_evidence"):
        build_accepted_path_authority(
            plan=_append_plan(), source_materialization=grounded.materialization
        )


# B --------------------------------------------------------------------------


def test_existing_file_append_preserves_original_bytes(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    authority = accepted_path_authority_from_verdict(
        _validate(plan, root, grounded.materialization).verdict
    )
    original = (root / TEST).read_bytes()

    result = ExecutorService.execute_file_ops(
        root, plan[0]["ops"], accepted_path_authority=authority
    )

    assert result["success"], result
    assert result["files_changed"] == [TEST]
    assert (root / TEST).read_bytes() == original + APPENDED.encode("utf-8")
    assert (root / IMPL).read_text(encoding="utf-8").startswith("def add")


# C --------------------------------------------------------------------------


def test_target_changed_after_evidence_is_refused_without_mutation(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    target = root / TEST
    target.write_text(target.read_text(encoding="utf-8") + "# drift\n")
    os.utime(target, ns=(1, 1))
    changed = target.read_bytes()

    # Grounding preflight refuses the stale version.
    stale = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=grounded.materialization
    )
    assert stale.failure_code == POST_PLAN_GROUNDING_VERSION_STALE
    # No Path Authority is minted against the moved version.
    verdict = _validate(plan, root, grounded.materialization).verdict
    assert accepted_path_authority_from_verdict(verdict) is None
    assert target.read_bytes() == changed


# D / E / F ------------------------------------------------------------------


def test_append_grants_no_authority_over_other_paths(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    authority = accepted_path_authority_from_verdict(
        _validate(plan, root, grounded.materialization).verdict
    )
    (root / "tests/test_other.py").write_text("X = 1\n", encoding="utf-8")

    result = ExecutorService.execute_file_ops(
        root,
        [{"op": "append_file", "path": "tests/test_other.py", "content": "Y = 2\n"}],
        accepted_path_authority=authority,
    )

    assert not result["success"]
    assert result["authority_error"]["code"] == "authority_missing"
    assert (root / "tests/test_other.py").read_text(encoding="utf-8") == "X = 1\n"

    protected = ground_post_plan_source_materialization(
        _append_plan(".git/config"),
        project_dir=root,
        source_materialization=_initial(root),
    )
    assert protected.failure_code in {
        POST_PLAN_GROUNDING_PROTECTED,
        POST_PLAN_GROUNDING_PATH_REJECTED,
    }


def test_append_to_missing_target_creates_nothing(tmp_path):
    root = _workspace(tmp_path)
    missing = ground_post_plan_source_materialization(
        _append_plan("tests/test_absent.py"),
        project_dir=root,
        source_materialization=_initial(root),
    )
    assert missing.failure_code == POST_PLAN_GROUNDING_MISSING

    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    authority = accepted_path_authority_from_verdict(
        _validate(plan, root, grounded.materialization).verdict
    )
    (root / TEST).unlink()
    result = ExecutorService.execute_file_ops(
        root, plan[0]["ops"], accepted_path_authority=authority
    )
    assert not result["success"]
    assert result["authority_error"]["code"] == "grant_class_mismatch"
    assert not (root / TEST).exists()


def test_unsupported_append_targets_stay_refused(tmp_path):
    root = _workspace(tmp_path)
    (root / "tests/link.py").symlink_to(root / TEST)
    (root / "tests/latin.py").write_bytes(
        b"# " + b"x" * 6000 + b"\n" + "café".encode("latin-1") + b"\n"
    )
    initial = _initial(root)

    def ground(path):
        return ground_post_plan_source_materialization(
            _append_plan(path), project_dir=root, source_materialization=initial
        )

    assert ground("tests/link.py").failure_code == POST_PLAN_GROUNDING_SYMLINK
    assert ground("../outside.py").failure_code == POST_PLAN_GROUNDING_PATH_REJECTED
    # Not valid UTF-8 beyond the binary sample: refused, never appended to.
    assert ground("tests/latin.py").failure_code == (
        POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    )


# G --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "operations",
    [
        [{"op": "replace_in_file", "path": TEST, "old": "missing anchor", "new": "x"}],
        [{"op": "replace_in_file", "path": TEST, "old": "== 1", "new": "== 2"}],
        [
            {"op": "append_file", "path": TEST, "content": APPENDED},
            {
                "op": "replace_in_file",
                "path": TEST,
                "old": "missing anchor",
                "new": "x",
            },
        ],
    ],
    ids=["missing-anchor", "ambiguous-anchor", "append-mixed-with-replace"],
)
def test_replacement_targets_keep_their_own_evidence_contract(tmp_path, operations):
    root = _workspace(tmp_path)
    plan = _append_plan()
    plan[0]["ops"] = operations

    result = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )

    assert result.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    assert result.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE


def test_whole_file_rewrite_still_requires_visible_complete_source(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    rewrite = _append_plan()
    rewrite[0]["description"] = "Rewrite the whole test file."
    rewrite[0]["ops"] = [
        {
            "op": "write_file",
            "path": TEST,
            "content": _large_test_source() + APPENDED,
            "intent": "replace_entire_file",
        }
    ]

    verdict = _validate(rewrite, root, grounded.materialization).verdict

    assert verdict.status not in {"accepted", "warning"}
    assert accepted_path_authority_from_verdict(verdict) is None


# L --------------------------------------------------------------------------


def test_operation_admission_does_not_override_snapshot_refusal(tmp_path):
    root = _workspace(tmp_path, cases=24000)
    assert (root / TEST).stat().st_size > 1024 * 1024
    plan = _append_plan()

    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )

    assert grounded.ok
    with pytest.raises(SandboxSnapshotRejected, match="snapshot_file_too_large"):
        build_workspace_snapshot(root)


def test_publication_refuses_baseline_drift_for_appended_file(tmp_path):
    root = _workspace(tmp_path)
    plan = _append_plan()
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=_initial(root)
    )
    authority = accepted_path_authority_from_verdict(
        _validate(plan, root, grounded.materialization).verdict
    )
    baseline = tmp_path / "baseline"
    (baseline / "tests").mkdir(parents=True)
    (baseline / TEST).write_bytes((root / TEST).read_bytes() + b"# drift\n")

    with pytest.raises(PathAuthorityError, match="publication_baseline_conflict"):
        BaselinePromotionService(None)._preflight_target_baselines(
            baseline_dir=baseline,
            change_set={"modified_files": [TEST]},
            publication_authority={"_authority": authority},
        )
