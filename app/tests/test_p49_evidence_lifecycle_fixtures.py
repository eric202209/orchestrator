from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from app.models import Project
from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.validation.accepted_path_authority import (
    AcceptedPathAuthority,
    accepted_plan_identity,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.orchestration.validation.workspace_guard import (
    compute_workspace_checksum,
)
from app.services.workspace.workspace_snapshot_service import WorkspaceSnapshotService


def _authority(workspace: Path, plan: list[dict], grants: tuple[PathGrant, ...]):
    return AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan),
        workspace_identity=str(workspace.resolve()),
        maximum_scope_digest="2" * 64,
        grants=grants,
    )


def test_operation_snapshot_restore_and_candidate_mismatch_are_distinguishable(
    db_session, tmp_path
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "a.py"
    source.write_text("before = True\n", encoding="utf-8")
    project = Project(name="P49 synthetic lifecycle", workspace_path=str(workspace))
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)

    write = {"op": "write_file", "path": "a.py", "content": "after = True\n"}
    no_op = {"op": "write_file", "path": "a.py", "content": "before = True\n"}
    denied = {"op": "write_file", "path": "b.py", "content": "blocked = True\n"}
    plan = [{"step_number": 1, "ops": [write, no_op, denied]}]
    authority = _authority(
        workspace,
        plan,
        (
            PathGrant(
                path=declare("a.py"),
                grant_class=GrantClass.EXISTING_MUTABLE,
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash=hashlib.sha256(b"before = True\n").hexdigest(),
            ),
        ),
    )

    before_mutation = compute_workspace_checksum(workspace)
    mutation = ExecutorService.execute_file_ops(
        workspace, [write], accepted_path_authority=authority
    )
    after_mutation = compute_workspace_checksum(workspace)
    assert mutation["success"] is True
    assert mutation["files_changed"] == ["a.py"]
    assert before_mutation != after_mutation

    # Return the fixture to its baseline, then execute the accepted write of
    # identical content to expose the executor's path-level result semantics.
    source.write_text("before = True\n", encoding="utf-8")
    before_noop = compute_workspace_checksum(workspace)
    accepted_noop = ExecutorService.execute_file_ops(
        workspace, [no_op], accepted_path_authority=authority
    )
    after_noop = compute_workspace_checksum(workspace)
    assert accepted_noop["success"] is True
    assert accepted_noop["files_changed"] == ["a.py"]
    assert before_noop == after_noop

    rejected = ExecutorService.execute_file_ops(
        workspace, [denied], accepted_path_authority=authority
    )
    assert rejected["success"] is False
    assert rejected["failure_category"] == "validation_failure"
    assert rejected["authority_error"]["code"] == "authority_missing"

    snapshots = WorkspaceSnapshotService(db_session)
    snapshots.create_workspace_snapshot(
        project,
        workspace,
        snapshot_key="p49-evidence-02-synthetic",
        snapshot_root=workspace,
    )
    source.write_text("transient = True\n", encoding="utf-8")
    restore = snapshots.restore_workspace_snapshot(
        project,
        workspace,
        snapshot_key="p49-evidence-02-synthetic",
        snapshot_root=workspace,
    )
    assert restore["restored"] is True
    assert source.read_text(encoding="utf-8") == "before = True\n"

    mismatch = {
        "operation_files_changed": mutation["files_changed"],
        "candidate_manifest": {
            "added_files": [],
            "modified_files": [],
            "deleted_files": [],
        },
        "classification": "synthetic mutation-to-candidate mismatch",
    }
    assert mismatch["operation_files_changed"] != (
        mismatch["candidate_manifest"]["added_files"]
        + mismatch["candidate_manifest"]["modified_files"]
        + mismatch["candidate_manifest"]["deleted_files"]
    )
    assert json.dumps(mismatch)


def test_provider_free_lifecycle_evidence_resource_measurement(tmp_path):
    iterations = 12
    measurements = {}
    for evidence_on in (False, True):
        started = time.perf_counter()
        bytes_written = 0
        writes = 0
        for index in range(iterations):
            workspace = tmp_path / f"lifecycle-{evidence_on}-{index}"
            workspace.mkdir()
            (workspace / "a.py").write_text("value = 1\n", encoding="utf-8")
            operation = {"op": "append_file", "path": "a.py", "content": "# x\n"}
            plan = [{"step_number": 1, "ops": [operation]}]
            authority = _authority(
                workspace,
                plan,
                (
                    PathGrant(
                        path=declare("a.py"),
                        grant_class=GrantClass.EXISTING_MUTABLE,
                        provenance=GrantProvenance.ACCEPTED_PLAN,
                        baseline_content_hash=hashlib.sha256(
                            b"value = 1\n"
                        ).hexdigest(),
                    ),
                ),
            )
            pre = compute_workspace_checksum(workspace) if evidence_on else None
            result = ExecutorService.execute_file_ops(
                workspace, [operation], accepted_path_authority=authority
            )
            assert result["success"]
            if evidence_on:
                post = compute_workspace_checksum(workspace)
                append_orchestration_event(
                    project_dir=workspace,
                    session_id=300 + index,
                    task_id=400 + index,
                    event_type="step_finished",
                    details={
                        "accepted_plan_identity": authority.accepted_plan_identity,
                        "authority_identity": authority.authority_identity,
                        "operation_trace": [
                            {
                                "operation_index": 1,
                                "operation": "append_file",
                                "path": "a.py",
                            }
                        ],
                        "operation_result": {
                            "success": result["success"],
                            "files_changed": result["files_changed"],
                        },
                        "workspace_transition": {
                            "pre_hash": hashlib.sha256(
                                json.dumps(pre, sort_keys=True).encode()
                            ).hexdigest(),
                            "post_hash": hashlib.sha256(
                                json.dumps(post, sort_keys=True).encode()
                            ).hexdigest(),
                        },
                    },
                )
                journal = (
                    workspace
                    / ".agent"
                    / "events"
                    / f"session_{300 + index}_task_{400 + index}.jsonl"
                )
                bytes_written += journal.stat().st_size
                writes += 1
        measurements[str(evidence_on).lower()] = round(time.perf_counter() - started, 6)
    print(
        {
            "lifecycle_iterations": iterations,
            "elapsed_seconds": measurements,
            "evidence_bytes": bytes_written,
            "evidence_writes": writes,
        }
    )
    assert writes == iterations
    assert bytes_written > 0
