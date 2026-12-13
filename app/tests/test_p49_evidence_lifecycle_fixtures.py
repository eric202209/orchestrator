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


def test_mutation_to_candidate_chain_through_production_change_set_owner(
    db_session, isolated_workspace_root
):
    """P49-VERIFY-03 Work D: Plan/APA -> operation -> workspace -> Change Set.

    Uses the production pre-run snapshot, Executor, restore and Change Set
    owners on isolated storage. A retained change, an accepted no-op and a
    restored mutation must be distinguishable from the collected evidence.
    """

    from app.models import Session as SessionModel
    from app.models import Task, TaskExecution, TaskStatus
    from app.services.orchestration.execution.runtime import (
        restore_workspace_after_abort,
        snapshot_workspace_before_run,
        workspace_snapshot_key,
    )
    from app.services.orchestration.validation.candidate_checks import (
        candidate_delta_identity,
    )
    from app.services.tasks.service import TaskService

    workspace = isolated_workspace_root / "p49-verify-03-d"
    workspace.mkdir(parents=True)
    source = workspace / "a.py"
    baseline = b"before = True\n"
    source.write_bytes(baseline)
    project = Project(name="P49 VERIFY-03 D", workspace_path=str(workspace))
    db_session.add(project)
    db_session.flush()
    session = SessionModel(project_id=project.id, name="p49-verify-03-d")
    task = Task(project_id=project.id, title="Work D", description="synthetic")
    db_session.add_all([session, task])
    db_session.commit()
    task_service = TaskService(db_session)

    def run_case(attempt: int, ops: list[dict], *, restore: bool) -> dict:
        source.write_bytes(baseline)
        execution = TaskExecution(
            session_id=session.id,
            task_id=task.id,
            attempt_number=attempt,
            status=TaskStatus.RUNNING,
        )
        db_session.add(execution)
        db_session.commit()
        snapshot_workspace_before_run(
            task_service,
            project,
            task.id,
            workspace,
            task_execution_id=execution.id,
            preserve_project_root_rules=False,
        )
        plan = [{"step_number": 1, "ops": ops}]
        authority = _authority(
            workspace,
            plan,
            (
                PathGrant(
                    path=declare("a.py"),
                    grant_class=GrantClass.EXISTING_MUTABLE,
                    provenance=GrantProvenance.ACCEPTED_PLAN,
                    baseline_content_hash=hashlib.sha256(baseline).hexdigest(),
                ),
            ),
        )
        pre = compute_workspace_checksum(workspace)
        operation = ExecutorService.execute_file_ops(
            workspace, ops, accepted_path_authority=authority
        )
        post = compute_workspace_checksum(workspace)
        restored = (
            restore_workspace_after_abort(
                task_service,
                project,
                task.id,
                workspace,
                task_execution_id=execution.id,
                preserve_project_root_rules=False,
            )
            if restore
            else None
        )
        change_set = task_service.persist_task_execution_change_set(
            project,
            task,
            session_id=session.id,
            task_execution_id=execution.id,
            snapshot_key=workspace_snapshot_key(task.id, execution.id),
            target_dir=workspace,
            preserve_project_root_rules=False,
            status=TaskStatus.DONE.value,
        )
        record = task_service.changesets.get_task_execution_change_set(
            task_execution_id=execution.id
        )
        return {
            "plan_identity": accepted_plan_identity(plan),
            "authority_identity": authority.authority_identity,
            "operation": operation,
            "net_changed": pre != post,
            "restored": (restored or {}).get("restored"),
            "change_set": change_set,
            "record": record,
            "identity": candidate_delta_identity(change_set),
        }

    write = {"op": "write_file", "path": "a.py", "content": "after = True\n"}
    same = {"op": "write_file", "path": "a.py", "content": "before = True\n"}
    retained = run_case(1, [write], restore=False)
    retained_identity = retained["identity"]
    retained_manifest = json.loads(
        Path(retained["change_set"]["artifact_manifest_path"]).read_text()
    )
    retained_captured = (
        Path(retained["change_set"]["artifact_path"]) / "a.py"
    ).read_bytes()
    no_op = run_case(2, [same], restore=False)
    restored = run_case(3, [write], restore=True)

    for case in (retained, no_op, restored):
        assert case["operation"]["success"] is True
        assert case["operation"]["files_changed"] == ["a.py"]
        assert (
            case["record"]["task_execution_id"]
            == case["change_set"]["task_execution_id"]
        )
    # Retained change: net mutation, non-empty persisted candidate.
    assert retained["net_changed"] is True
    assert retained["change_set"]["modified_files"] == ["a.py"]
    assert retained["record"]["changed_count"] == 1
    assert retained_captured == b"after = True\n"
    assert (
        retained_manifest["task_execution_id"]
        == retained["change_set"]["task_execution_id"]
    )
    # Accepted no-op: the executor reports the path, but nothing changed.
    assert no_op["net_changed"] is False
    assert no_op["record"]["changed_count"] == 0
    # Mutation then restoration: net change at the step, restore succeeded,
    # empty retained candidate.
    assert restored["net_changed"] is True
    assert restored["restored"] is True
    assert restored["record"]["changed_count"] == 0
    assert source.read_bytes() == baseline
    # Empty candidates share one delta identity; the retained change does not.
    assert no_op["identity"] == restored["identity"] != retained_identity
    # The candidate identity binds content: drift after capture is a mismatch
    # under the coordinator's equality rule.
    source.write_bytes(b"drifted = True\n")
    assert candidate_delta_identity(retained["change_set"]) != retained_identity
    # Plan/APA identities stay correlated per execution.
    assert retained["plan_identity"] == restored["plan_identity"]
    assert retained["authority_identity"] == restored["authority_identity"]
