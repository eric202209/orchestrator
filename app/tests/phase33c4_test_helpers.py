"""Small explicit APA fixtures for legacy provider-free executor tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from app.models import TaskCheckpoint

from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)


def executor_test_authority(
    project_dir: Path,
    ops: list[dict[str, Any]],
    *,
    plan: Any = None,
    existing_paths: list[str] | tuple[str, ...] = (),
) -> AcceptedPathAuthority:
    """Construct test-only grants for an explicit legacy executor fixture.

    Production code never infers these grants.  Existing executor unit tests
    exercise the file-operation mechanics directly, so this fixture supplies
    the authority those tests previously omitted.
    """

    root = Path(project_dir).resolve()
    existing_path_set = set(existing_paths)
    grants: dict[str, PathGrant] = {}
    operations = list(ops)
    for existing_path in existing_paths:
        operations.append(
            {"op": "replace_in_file", "path": existing_path, "old": "", "new": ""}
        )
    for operation in operations:
        if not isinstance(operation, dict):
            continue
        op_name = str(operation.get("op") or "")
        if op_name == "mkdir":
            continue
        try:
            path = declare(operation.get("path"))
        except Exception:
            continue
        target = root / path.value
        if path.value in existing_path_set or op_name == "replace_in_file":
            grant_class = GrantClass.EXISTING_MUTABLE
        elif op_name == "delete_file":
            grant_class = GrantClass.DELETION_AUTHORIZED
        elif target.exists():
            grant_class = GrantClass.EXISTING_MUTABLE
        else:
            grant_class = GrantClass.CREATION_AUTHORIZED
        baseline = None
        if grant_class in {
            GrantClass.EXISTING_MUTABLE,
            GrantClass.DELETION_AUTHORIZED,
        }:
            try:
                baseline = hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError:
                baseline = "0" * 64
        grants[path.value] = PathGrant(
            path=path,
            grant_class=grant_class,
            provenance=GrantProvenance.ACCEPTED_PLAN,
            baseline_content_hash=baseline,
        )
    return AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(
            plan if plan is not None else [{"step_number": 1, "ops": ops}]
        ),
        workspace_identity=str(root),
        maximum_scope_digest="b" * 64,
        grants=tuple(grants.values()),
    )


def reseal_executor_test_authority(ctx: Any) -> None:
    """Re-observe existing-file grant baselines after a fixture wrote files.

    P47-CORE-25: Execution admission compares each ``existing_mutable`` grant
    with the Runtime Workspace file before the first mutation; P50-CORE-20-R1
    extends that fence to ``deletion_authorized`` grants.  Production
    observes that hash when the Plan is accepted; these legacy fixtures mint
    the authority first and write the files afterwards.  A missing file keeps
    its placeholder hash and is still refused.
    """

    root = Path(ctx.orchestration_state.project_dir).resolve()
    checkpoints = (
        ctx.db.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.session_id == ctx.session_id,
            TaskCheckpoint.task_id == ctx.task_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .all()
    )
    for checkpoint in checkpoints:
        snapshot = json.loads(checkpoint.state_snapshot or "{}")
        details = snapshot.get("details") or {}
        payload = details.get("accepted_path_authority")
        if not payload:
            continue
        authority = AcceptedPathAuthority.from_dict(payload)
        grants = []
        for grant in authority.grants:
            target = root / grant.path.value
            if (
                grant.grant_class
                in {GrantClass.EXISTING_MUTABLE, GrantClass.DELETION_AUTHORIZED}
                and target.is_file()
            ):
                grant = PathGrant(
                    path=grant.path,
                    grant_class=grant.grant_class,
                    provenance=grant.provenance,
                    baseline_content_hash=hashlib.sha256(
                        target.read_bytes()
                    ).hexdigest(),
                )
            grants.append(grant)
        details["accepted_path_authority"] = AcceptedPathAuthority.create(
            accepted_plan_identity=authority.accepted_plan_identity,
            workspace_identity=authority.workspace_identity,
            maximum_scope_digest=authority.maximum_scope_digest,
            grants=tuple(grants),
        ).to_dict()
        checkpoint.state_snapshot = json.dumps(snapshot)
    ctx.db.flush()


def execute_step_loop_with_observed_baselines(*, ctx: Any, **kwargs: Any) -> Any:
    """``execute_step_loop`` after :func:`reseal_executor_test_authority`."""

    from app.services.orchestration.phases.execution_loop import execute_step_loop

    reseal_executor_test_authority(ctx)
    return execute_step_loop(ctx=ctx, **kwargs)
