"""P50-CORE-20-R1: bounded deletion authority (operator declaration + grounding).

Provider-free: real files in tmp_path, the real source materializer, the real
Plan validator, Accepted Path Authority builder, execution fence, executor
authorization and review policy. No model, queue or live state.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.review_policy.change_sets import (
    decide_change_set_review,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
    operator_deletion_declaration,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    PathAuthorityError,
    PathGrantError,
    require_unchanged_mutation_baselines,
)
from app.services.orchestration.validation.validator import ValidatorService

LEGACY = "def encode(note):\n    return '|'.join(note)\n"
STORE = "from notes.legacy_io import encode\n"
VERIFY = "python3 -m pytest -q tests/test_store.py"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "notes").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "notes" / "__init__.py").write_text("")
    (root / "notes" / "legacy_io.py").write_text(LEGACY)
    (root / "notes" / "old_util.py").write_text("X = 1\n")
    (root / "notes" / "store.py").write_text(STORE)
    (root / "tests" / "test_store.py").write_text("def test_ok():\n    assert True\n")
    return root


def _plan(*ops: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "step_number": 1,
            "description": "Switch the store to the new codec and remove legacy_io",
            "commands": [],
            "ops": list(ops),
            "verification": VERIFY,
            "rollback": None,
            "expected_files": ["notes/store.py"],
        }
    ]


WRITE_STORE = {
    "op": "write_file",
    "path": "notes/store.py",
    "content": "import json\n",
}
DELETE_LEGACY = {"op": "delete_file", "path": "notes/legacy_io.py"}


def _validate(
    project: Path,
    plan,
    description: str,
    grounded=("notes/legacy_io.py",),
    hint: str | None = None,
):
    materialization = materialize_planner_source_context(
        project,
        task_description=description if hint is None else hint,
        expected_paths=["notes/store.py", *grounded],
        workspace_identity=str(project),
    )
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=description,
        execution_profile="implementation",
        project_dir=project,
        title="Replace legacy encoding",
        description=description,
        source_materialization=materialization,
    )


def _grants(verdict) -> dict[str, Any]:
    authority = accepted_path_authority_from_verdict(verdict.verdict)
    assert authority is not None, verdict.verdict.reasons
    return {grant.path.value: grant for grant in authority.grants}


def _reasons(verdict) -> str:
    return " | ".join(verdict.verdict.reasons) + json.dumps(
        verdict.verdict.details.get("accepted_path_authority_error") or {}
    )


# ------------------------------------------------------- declaration parsing


@pytest.mark.parametrize(
    "text, authorized, required",
    [
        ("Delete: notes/legacy_io.py", {"notes/legacy_io.py"}, {"notes/legacy_io.py"}),
        (
            "Use JSON.\nDelete: `notes/legacy_io.py`, notes/old_util.py\n",
            {"notes/legacy_io.py", "notes/old_util.py"},
            {"notes/legacy_io.py", "notes/old_util.py"},
        ),
        ("May delete: notes/old_util.py", {"notes/old_util.py"}, set()),
        (
            "delete:   ./notes/legacy_io.py  ",
            {"notes/legacy_io.py"},
            {"notes/legacy_io.py"},
        ),
    ],
)
def test_explicit_declarations_authorize_exact_files(text, authorized, required):
    declaration = operator_deletion_declaration(text)
    assert declaration.refusal is None
    assert declaration.authorized == authorized
    assert declaration.required == required


@pytest.mark.parametrize(
    "text",
    [
        "Delete notes/legacy_io.py, which nothing uses.",  # prose, no declaration
        "Refactor notes/legacy_io.py to use JSON.",
        "Fix notes/legacy_io.py.",
        "Do not delete notes/legacy_io.py.",
        "Remove unused code inside notes/legacy_io.py.",
        "Delete all obsolete files.",
    ],
)
def test_d_e_mentions_and_prose_grant_nothing(text):
    declaration = operator_deletion_declaration(text)
    assert declaration.authorized == frozenset()
    assert declaration.refusal is None


@pytest.mark.parametrize(
    "text, refusal",
    [
        ("Delete:", "deletion_declaration_empty"),
        ("Delete: notes/*.py", "deletion_declaration_path_unsupported"),
        ("Delete: notes/", "deletion_declaration_path_unsupported"),
        ("Delete: all obsolete files", None),  # words are not file paths
        ("Delete: ../secret.py", "deletion_declaration_path_unsupported"),
        ("Delete: /etc/passwd", "deletion_declaration_path_unsupported"),
        (
            "Delete: .agent/publication-attempt.json",
            "deletion_declaration_path_unsupported",
        ),
        ("Delete: .git/config", "deletion_declaration_path_unsupported"),
        (
            "Delete: notes/legacy_io.py\nDo not delete notes/legacy_io.py yet.",
            "deletion_declaration_contradicted",
        ),
    ],
)
def test_f_l_m_n_unsupported_or_contradictory_declarations_refuse(text, refusal):
    declaration = operator_deletion_declaration(text)
    assert declaration.authorized == frozenset() or refusal is None
    if refusal is None:
        # Bare words parse as relative names; no grounded file matches them,
        # so Accepted Path Authority still refuses (see test_k).
        assert declaration.refusal is None
    else:
        assert declaration.refusal and declaration.refusal.startswith(refusal)


# ------------------------------------------------- Accepted Path Authority


def test_a_declared_grounded_deletion_gets_a_bound_grant(project):
    verdict = _validate(
        project,
        _plan(WRITE_STORE, DELETE_LEGACY),
        "Use JSON in the store.\nDelete: notes/legacy_io.py",
    )
    grants = _grants(verdict)
    grant = grants["notes/legacy_io.py"]
    assert grant.grant_class is GrantClass.DELETION_AUTHORIZED
    assert grant.provenance.value == "task_explicit_scope"
    assert grant.baseline_content_hash == hashlib.sha256(LEGACY.encode()).hexdigest()
    assert grants["notes/store.py"].grant_class is GrantClass.EXISTING_MUTABLE


def test_b_multiple_declared_deletions(project):
    verdict = _validate(
        project,
        _plan(
            WRITE_STORE,
            DELETE_LEGACY,
            {"op": "delete_file", "path": "notes/old_util.py"},
        ),
        "Delete: notes/legacy_io.py, notes/old_util.py",
        grounded=("notes/legacy_io.py", "notes/old_util.py"),
    )
    grants = _grants(verdict)
    assert {
        path
        for path, grant in grants.items()
        if grant.grant_class is GrantClass.DELETION_AUTHORIZED
    } == {"notes/legacy_io.py", "notes/old_util.py"}


def test_c_ordinary_edit_unchanged(project):
    verdict = _validate(project, _plan(WRITE_STORE), "Use JSON in the store.")
    grants = _grants(verdict)
    assert grants["notes/store.py"].grant_class is GrantClass.EXISTING_MUTABLE
    assert all(
        grant.grant_class is not GrantClass.DELETION_AUTHORIZED
        for grant in grants.values()
    )


@pytest.mark.parametrize(
    "description",
    [
        "Delete notes/legacy_io.py, which nothing else uses.",  # D: prose only
        "Do not delete notes/legacy_io.py.",  # E
        "Use JSON in the store.",  # G: model-only deletion request
        "Delete: notes/old_util.py",  # H: outside the declared scope
    ],
)
def test_d_e_g_h_plan_deletion_without_matching_declaration_is_refused(
    project, description
):
    verdict = _validate(
        project,
        _plan(WRITE_STORE, DELETE_LEGACY),
        description,
        grounded=("notes/legacy_io.py", "notes/old_util.py"),
    )
    assert "accepted_path_authority" not in verdict.verdict.details
    assert "deletion_authorization_unavailable" in _reasons(verdict) or (
        "required_deletion_missing" in _reasons(verdict)
    )


def test_f_ambiguous_declaration_refuses_the_plan(project):
    verdict = _validate(
        project, _plan(WRITE_STORE, DELETE_LEGACY), "Delete: notes/*.py"
    )
    assert verdict.verdict.rejected
    assert verdict.verdict.details["deletion_declaration_refused"].startswith(
        "deletion_declaration_path_unsupported"
    )


def test_i_missing_whole_file_hash_is_refused(project):
    # Declared and requested, but never grounded: no record, no hash.
    verdict = _validate(
        project,
        _plan(WRITE_STORE, DELETE_LEGACY),
        "Delete: notes/legacy_io.py",
        grounded=(),
        hint="Use JSON in the store.",
    )
    assert "accepted_path_authority" not in verdict.verdict.details
    assert "deletion_source_evidence_missing" in _reasons(verdict)


def test_k_nonexistent_file_is_refused(project):
    verdict = _validate(
        project,
        _plan(WRITE_STORE, {"op": "delete_file", "path": "notes/missing.py"}),
        "Delete: notes/missing.py",
        grounded=("notes/missing.py",),
    )
    assert not verdict.verdict.accepted
    assert "accepted_path_authority" not in verdict.verdict.details
    assert any(
        code in _reasons(verdict)
        for code in (
            "deletion_source_evidence_missing",
            "planning_source_materialization_unavailable",
        )
    )


def test_deleting_and_writing_the_same_path_is_refused(project):
    verdict = _validate(
        project,
        _plan(
            {"op": "write_file", "path": "notes/legacy_io.py", "content": "X = 2\n"},
            DELETE_LEGACY,
        ),
        "Delete: notes/legacy_io.py",
    )
    assert "accepted_path_authority" not in verdict.verdict.details
    assert "deletion_target_also_mutated" in _reasons(verdict)


def test_p_required_deletion_omitted_by_plan_is_not_accepted(project):
    verdict = _validate(
        project, _plan(WRITE_STORE), "Use JSON.\nDelete: notes/legacy_io.py"
    )
    assert not verdict.verdict.accepted
    assert verdict.verdict.details["required_deletion_missing"] == [
        "notes/legacy_io.py"
    ]


def test_may_delete_does_not_require_the_deletion(project):
    verdict = _validate(
        project, _plan(WRITE_STORE), "Use JSON.\nMay delete: notes/legacy_io.py"
    )
    assert "required_deletion_missing" not in verdict.verdict.details
    assert verdict.verdict.details.get("accepted_path_authority") is not None


def test_o_repaired_plan_adding_an_undeclared_deletion_is_refused(project):
    # A Planning Repair answer is validated by the same validate_plan call.
    first = _validate(project, _plan(WRITE_STORE), "Use JSON in the store.")
    assert first.verdict.details.get("accepted_path_authority") is not None
    repaired = _validate(
        project,
        _plan(WRITE_STORE, {"op": "delete_file", "path": "notes/old_util.py"}),
        "Use JSON in the store.",
        grounded=("notes/old_util.py",),
    )
    assert "accepted_path_authority" not in repaired.verdict.details
    assert "deletion_authorization_unavailable" in _reasons(repaired)


# ------------------------------------------------- execution-time controls


def _accepted_authority(project: Path):
    verdict = _validate(
        project, _plan(WRITE_STORE, DELETE_LEGACY), "Delete: notes/legacy_io.py"
    )
    return accepted_path_authority_from_verdict(verdict.verdict)


def test_j_changed_source_identity_blocks_the_first_mutation(project):
    authority = _accepted_authority(project)
    require_unchanged_mutation_baselines(authority, project)  # unchanged: ok
    (project / "notes" / "legacy_io.py").write_text(LEGACY + "# edited\n")
    with pytest.raises(PathGrantError) as drift:
        require_unchanged_mutation_baselines(authority, project)
    assert drift.value.code == "execution_baseline_drift"


def test_m_symlinked_deletion_target_is_refused(project, tmp_path):
    authority = _accepted_authority(project)
    outside = tmp_path / "outside.py"
    outside.write_text(LEGACY)
    target = project / "notes" / "legacy_io.py"
    target.unlink()
    os.symlink(outside, target)
    with pytest.raises(PathAuthorityError) as refused:
        ExecutorService._authorize_file_op(project, DELETE_LEGACY, authority)
    assert refused.value.code == "path_symlink_rejected"
    assert outside.exists()


def test_executor_deletes_only_with_the_grant(project):
    authority = _accepted_authority(project)
    assert (
        ExecutorService._authorize_file_op(project, DELETE_LEGACY, authority)
        == "notes/legacy_io.py"
    )
    with pytest.raises(PathAuthorityError) as refused:
        ExecutorService._authorize_file_op(
            project, {"op": "delete_file", "path": "notes/old_util.py"}, authority
        )
    assert refused.value.code == "authority_missing"


def test_q_authority_is_bound_to_the_accepted_plan(project):
    one = _accepted_authority(project)
    other = accepted_path_authority_from_verdict(
        _validate(
            project,
            _plan({**WRITE_STORE, "content": "import json  # v2\n"}, DELETE_LEGACY),
            "Delete: notes/legacy_io.py",
        ).verdict
    )
    assert one.accepted_plan_identity != other.accepted_plan_identity
    assert one.authority_identity != other.authority_identity


# ------------------------------------------------------ publication controls


def test_r_deleting_candidate_is_never_auto_published():
    change_set = {
        "task_execution_id": 1,
        "added_files": [],
        "modified_files": ["notes/store.py"],
        "deleted_files": ["notes/legacy_io.py"],
        "added_count": 0,
        "modified_count": 1,
        "deleted_count": 1,
    }
    decision = decide_change_set_review(
        change_set,
        workspace_review_policy="auto_publish_all",
        workflow_profile="default",
    )
    assert decision["held_for_review"] is True
    assert decision["outcome"] != "auto_promote"


def test_completion_refuses_a_candidate_missing_a_required_deletion(project):
    plan = _plan(WRITE_STORE, DELETE_LEGACY)
    verdict = ValidatorService.validate_task_completion(
        project_dir=project,
        plan=plan,
        task_prompt="Delete: notes/legacy_io.py",
        description="Use JSON.\nDelete: notes/legacy_io.py",
        execution_profile="full_lifecycle",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["notes/store.py"],
            "change_set": {
                "modified_files": ["notes/store.py"],
                "added_files": [],
                "deleted_files": [],
            },
            "include_static_checks": False,
        },
    )
    assert verdict.details["required_deletion_not_in_candidate"] == [
        "notes/legacy_io.py"
    ]
    assert not verdict.accepted


def test_declared_deleted_file_is_not_an_expected_core_file(project):
    (project / "notes" / "legacy_io.py").unlink()
    description = "Replace notes/legacy_io.py with JSON.\nDelete: notes/legacy_io.py"
    verdict = ValidatorService.validate_task_completion(
        project_dir=project,
        plan=_plan(WRITE_STORE, DELETE_LEGACY),
        task_prompt=description,
        description=description,
        execution_profile="full_lifecycle",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["notes/store.py"],
            "change_set": {
                "modified_files": ["notes/store.py"],
                "added_files": [],
                "deleted_files": ["notes/legacy_io.py"],
            },
            "include_static_checks": False,
        },
    )
    assert "notes/legacy_io.py" not in verdict.details["expected_core_files"]
    assert "required_deletion_not_in_candidate" not in verdict.details
    assert not any(
        "Core implementation files are missing" in r for r in verdict.reasons
    )


def test_undeclared_mentioned_file_is_still_an_expected_core_file(project):
    (project / "notes" / "legacy_io.py").unlink()
    description = "Replace notes/legacy_io.py with JSON."
    verdict = ValidatorService.validate_task_completion(
        project_dir=project,
        plan=_plan(WRITE_STORE),
        task_prompt=description,
        description=description,
        execution_profile="full_lifecycle",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["notes/store.py"],
            "change_set": {"modified_files": ["notes/store.py"]},
            "include_static_checks": False,
        },
    )
    assert any("Core implementation files are missing" in r for r in verdict.reasons)


# ------------------------------------------------------ witness integrity

from app.services.workspace import baseline_promotion_service as bps  # noqa: E402
from app.services.workspace.project_mutation_lock import (  # noqa: E402
    ProjectPublicationUnresolvedError,
    project_mutation_lock,
    read_publication_attempt,
    write_publication_attempt,
)
from app.tests import (  # noqa: E402
    test_p50_core20_canonical_review_publication_integrity as core20,
)
from app.tests.test_p50_core20_canonical_review_publication_integrity import (  # noqa: E402
    KEEP_BEFORE,
    REAL_COPY,
    _accept,
    _candidate,
    _disposition,
    _owner,
    _tree,
    _witness,
)

# The CORE-20 API fixtures (file-backed WAL database, owner actor, client).
actor = core20.actor
client = core20.client
db_session_factory = core20.db_session_factory


def test_first_operation_that_changes_bytes_then_raises_keeps_the_witness(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "torn")
    assert (root / "keep.py").read_text() == KEEP_BEFORE

    def torn_copy(source_dir, relative, destination):
        destination.write_text("def keep(")  # bytes changed, then failure
        raise OSError("injected failure after a partial write")

    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(torn_copy)
    )
    response = _accept(client, "/change-set/accept", task.id, execution.id)
    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(REAL_COPY)
    )

    assert response.status_code == 409, response.text
    assert "publication_partially_applied" in response.text
    assert json.loads(_witness(root).read_text())["task_execution_id"] == execution.id
    assert _disposition(db_session_factory, execution.id) == "captured"
    # The torn project is not an ordinary baseline: every writer is refused.
    retry = _accept(client, "/change-set/accept", task.id, execution.id)
    assert retry.status_code == 409 and "publication_unresolved" in retry.text


def test_first_operation_that_raises_with_bytes_unchanged_clears_the_witness(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "clean")
    before = _tree(root)

    def failing_copy(source_dir, relative, destination):
        destination.write_text(destination.read_text())  # same bytes
        raise OSError("injected failure, destination unchanged")

    monkeypatch.setattr(
        bps.BaselinePromotionService,
        "_copy_publication_file",
        staticmethod(failing_copy),
    )
    response = _accept(client, "/change-set/accept", task.id, execution.id)
    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(REAL_COPY)
    )
    assert response.status_code >= 400
    assert _tree(root) == before
    assert not _witness(root).exists()


def test_symlinked_control_directory_fails_closed(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, root / ".agent")
    assert read_publication_attempt(root)["unreadable"] is True
    with pytest.raises(OSError):
        write_publication_attempt(root, {"schema": "x", "task_execution_id": 1})
    assert list(elsewhere.iterdir()) == []
    with pytest.raises(ProjectPublicationUnresolvedError):
        with project_mutation_lock(
            project_id=1, project_root=root, operation="execute_task", owner="t"
        ):
            pass


def test_plan_cannot_target_the_witness(project):
    verdict = _validate(
        project,
        _plan(
            WRITE_STORE,
            {
                "op": "write_file",
                "path": ".agent/publication-attempt.json",
                "content": "{}",
            },
        ),
        "Use JSON in the store.",
    )
    assert "accepted_path_authority" not in verdict.verdict.details


def test_deletion_declaration_cannot_target_the_witness(project):
    verdict = _validate(
        project,
        _plan(
            WRITE_STORE,
            {"op": "delete_file", "path": ".agent/publication-attempt.json"},
        ),
        "Delete: .agent/publication-attempt.json",
    )
    assert verdict.verdict.rejected
    assert "accepted_path_authority" not in verdict.verdict.details


# ------------------------------------------------------ stale-lock recovery


def test_terminal_recovery_never_removes_a_live_workers_lock(
    client, actor, db_session_factory, tmp_path
):
    """The Worker commits DONE, then still holds the lock for its tail work."""

    from app.models import Project, TaskExecution, TaskStatus

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "tail")
        project_id = project.id
        session_id = execution.session_id
        assert db.get(TaskExecution, execution.id).status == TaskStatus.DONE
    before = _tree(root)
    with project_mutation_lock(
        project_id=project_id,
        project_root=root,
        operation="execute_task",
        owner=f"session:{session_id}:task:{task.id}:execution:{execution.id}",
    ) as lock_path:
        token = json.loads(lock_path.read_text())["token"]
        response = _accept(client, "/change-set/accept", task.id, execution.id)
        assert response.status_code == 409, response.text
        assert lock_path.exists()
        assert json.loads(lock_path.read_text())["token"] == token
    assert _tree(root) == before
    assert _disposition(db_session_factory, execution.id) == "captured"
    with db_session_factory() as db:
        assert db.get(Project, project_id) is not None


def test_terminal_recovery_still_clears_a_dead_owners_pidless_lock(
    client, actor, db_session_factory, tmp_path
):
    """A legacy lock without a pid, left by this Task's terminal execution."""

    from app.services.workspace.project_mutation_lock import (
        _lock_path_for_project_root,
    )

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "legacy-lock")
        session_id = execution.session_id
    lock_path = _lock_path_for_project_root(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps(
            {
                "owner": f"session:{session_id}:task:{task.id}:execution:{execution.id}",
                "token": "legacy",
                "created_at_epoch": 4102444800,  # future: never age-reclaimed
            }
        )
    )
    response = _accept(client, "/change-set/accept", task.id, execution.id)
    assert response.status_code == 200, response.text
    assert _disposition(db_session_factory, execution.id) == "promoted"


# ------------------------------------------------------ retry ordering


def test_retry_committed_during_accept_is_not_overwritten(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    """Accept holds the lock and has done its fresh reads; a retry commits."""

    from app.api.v1.endpoints import tasks as tasks_endpoint
    from app.models import Task, TaskExecution, TaskStatus
    from app.tasks import worker

    monkeypatch.setattr(
        worker.execute_orchestration_task,
        "apply_async",
        lambda *a, **k: type("R", (), {"id": "stub"})(),
    )
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "race")
    real_publish = tasks_endpoint._publish_accepted_change_set
    seen: dict[str, Any] = {}

    def publish_after_retry(*args, **kwargs):
        retry = client.post(f"/api/v1/tasks/{task.id}/retry", json={})
        seen["retry"] = (retry.status_code, retry.text[:300])
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(
        tasks_endpoint, "_publish_accepted_change_set", publish_after_retry
    )
    response = _accept(client, "/change-set/accept", task.id, execution.id)
    with db_session_factory() as db:
        stored = db.get(Task, task.id)
        executions = (
            db.query(TaskExecution)
            .filter_by(task_id=task.id)
            .order_by(TaskExecution.id)
            .all()
        )
        seen["after"] = {
            "accept": response.status_code,
            "task_status": stored.status,
            "workspace_status": stored.workspace_status,
            "executions": [(e.id, e.status) for e in executions],
            "disposition": _disposition(db_session_factory, execution.id),
        }
    # The public retry admission takes the same project lock and is refused
    # while Accept holds it; Accept completes coherently.
    assert seen["retry"][0] == 409, seen
    assert "project_execution_serialization_conflict" in seen["retry"][1]
    assert seen["after"]["accept"] == 200
    assert seen["after"]["executions"] == [(execution.id, TaskStatus.DONE)]
    assert seen["after"]["workspace_status"] == "promoted"
    assert seen["after"]["disposition"] == "promoted"


def test_unadmitted_newer_execution_during_accept_keeps_its_state(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    """A creator outside the serialization admission commits mid-Accept."""

    from app.api.v1.endpoints import tasks as tasks_endpoint
    from app.models import Task, TaskExecution, TaskStatus
    from app.services.orchestration.run_state.transitions import (
        mark_task_attempt_pending,
    )
    from app.services.tasks.execution import create_task_execution

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, "race2")
        session_id = execution.session_id
    real_publish = tasks_endpoint._publish_accepted_change_set
    newer: dict[str, int] = {}

    def publish_after_newer_execution(*args, **kwargs):
        with db_session_factory() as other:
            stored = other.get(Task, task.id)
            mark_task_attempt_pending(
                task=stored, session_task_link=None, workspace_status="not_created"
            )
            newer["id"] = create_task_execution(
                other, session_id=session_id, task_id=task.id
            ).id
            other.commit()
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(
        tasks_endpoint, "_publish_accepted_change_set", publish_after_newer_execution
    )
    response = _accept(client, "/change-set/accept", task.id, execution.id)

    assert response.status_code == 200, response.text
    with db_session_factory() as db:
        stored = db.get(Task, task.id)
        latest = db.get(TaskExecution, newer["id"])
        assert latest.status == TaskStatus.PENDING
        # The newer execution's Task state is not overwritten by the older
        # candidate's acceptance.
        assert stored.status == TaskStatus.PENDING
        assert stored.workspace_status == "not_created"
    # The accepted candidate is published and recorded; the newer run starts
    # from that published project (its Worker needs the same lock).
    assert _disposition(db_session_factory, execution.id) == "promoted"
    assert (root / "new.py").exists()


# ------------------------------------------------- reconciliation contract


def _fail_second_copy(monkeypatch):
    calls = {"n": 0}

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("injected copy failure")
        return REAL_COPY(*args, **kwargs)

    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(wrapped)
    )


@pytest.mark.parametrize("case", ["a_restore", "b_complete"])
def test_reconciliation_cases_after_partial_publication(
    client, actor, db_session_factory, tmp_path, monkeypatch, case
):
    from app.tests.test_p50_core20_canonical_review_publication_integrity import (
        KEEP_AFTER,
        NEW,
    )

    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        _, task, execution, root = _candidate(db, tmp_path, case)
    before = _tree(root)
    _fail_second_copy(monkeypatch)
    response = _accept(client, "/change-set/accept", task.id, execution.id)
    monkeypatch.setattr(
        bps.BaselinePromotionService, "_copy_publication_file", staticmethod(REAL_COPY)
    )
    assert response.status_code == 409 and _witness(root).exists()
    # Removing the witness alone is not recovery: the operator first makes the
    # files agree with one recorded state.
    if case == "a_restore":
        (root / "keep.py").write_text(KEEP_BEFORE)
        (root / "new.py").unlink(missing_ok=True)
        assert _tree(root) == before
    else:
        (root / "keep.py").write_text(KEEP_AFTER)
        (root / "new.py").write_text(NEW)
    _witness(root).unlink()
    assert _disposition(db_session_factory, execution.id) == "captured"
    accepted = _accept(client, "/change-set/accept", task.id, execution.id)
    if case == "b_complete":
        # Files completed by hand cannot be recorded: the baseline fence
        # refuses them and nothing is changed. Completion goes through the
        # product only from the restored baseline (case A, then Accept).
        assert accepted.status_code == 409, accepted.text
        assert "publication_baseline_conflict" in accepted.text
        assert _disposition(db_session_factory, execution.id) == "captured"
        return
    assert accepted.status_code == 200, accepted.text
    assert _disposition(db_session_factory, execution.id) == "promoted"
    assert (root / "keep.py").read_text() == KEEP_AFTER
    assert (root / "new.py").read_text() == NEW
    assert not _witness(root).exists()


def test_retry_is_refused_before_queueing_in_an_unresolved_project(
    client, actor, db_session_factory, tmp_path, monkeypatch
):
    from app.models import TaskExecution
    from app.tasks import worker

    queued = []
    monkeypatch.setattr(
        worker.execute_orchestration_task,
        "apply_async",
        lambda *a, **k: queued.append(1),
    )
    _owner(db_session_factory, actor)
    with db_session_factory() as db:
        project, task, execution, root = _candidate(db, tmp_path, "blocked")
    write_publication_attempt(
        root, {"schema": "openclaw.publication_attempt.v1", "task_execution_id": 99}
    )
    response = client.post(f"/api/v1/tasks/{task.id}/retry", json={})
    assert response.status_code == 409, response.text
    assert "publication_unresolved" in response.text
    assert queued == []
    with db_session_factory() as db:
        assert db.query(TaskExecution).filter_by(task_id=task.id).count() == 1
