"""P46C-01-C5: a Plan accepted again by a later attempt resolves that attempt's authority.

Both attempts are canonical dispatches of one Task in one Session, run by the
production Worker.  Planning, validation, authority persistence, Execution
admission, completion, Change Set capture and publication are the product's own.
Provider responses are scripted.  A refusal test changes one persisted fact of
the running second attempt at the production consumer's own lookup.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import (
    Session as SessionModel,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.agents import agent_runtime
from app.services.orchestration.coordinators import completion_coordinator
from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxAuthorityError,
    SandboxExecutionContext,
    SandboxLocalExecutionRefused,
    resolve_attempt_authority,
)
from app.services.orchestration.phases import execution_loop
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    PathAuthorityError,
)
from app.services.session.session_runtime_service import queue_task_for_session
from app.services.workspace import baseline_promotion_service
from app.tasks import worker
from app.tests import test_p46c01_c3_planning_circuit_breaker as c3
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests.test_p41_product_01_deterministic_e2e import (
    _DeterministicProviderAdapter,
)
from app.tests.test_p41_product_03_maintenance_e2e import SLUG_SOURCE

product = c3.product
host, c2_env, no_network = c4.host, c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution


def _rows(db, model, **where):
    db.expire_all()
    return [
        {column.name: getattr(row, column.name) for column in model.__table__.columns}
        for row in db.query(model).filter_by(**where).order_by(model.id)
    ]


def _authority_rows(db, task_id) -> list[tuple[TaskCheckpoint, AcceptedPathAuthority]]:
    found = []
    for row in (
        db.query(TaskCheckpoint)
        .filter_by(task_id=task_id, checkpoint_type="validation_plan")
        .order_by(TaskCheckpoint.id)
    ):
        payload = json.loads(row.state_snapshot)["details"].get(
            "accepted_path_authority"
        )
        if payload:
            found.append((row, AcceptedPathAuthority.from_dict(payload)))
    return found


def _rewrite(row: TaskCheckpoint, authority: AcceptedPathAuthority) -> TaskCheckpoint:
    """The same accepted verdict carrying another valid authority."""

    verdict = json.loads(row.state_snapshot)
    verdict["details"]["accepted_path_authority"] = authority.to_dict()
    return TaskCheckpoint(
        task_id=row.task_id,
        session_id=row.session_id,
        checkpoint_type=row.checkpoint_type,
        state_snapshot=json.dumps(verdict),
    )


def _with(authority: AcceptedPathAuthority, **changes) -> AcceptedPathAuthority:
    fields = {
        "accepted_plan_identity": authority.accepted_plan_identity,
        "workspace_identity": authority.workspace_identity,
        "maximum_scope_digest": authority.maximum_scope_digest,
        "grants": authority.grants,
    }
    return AcceptedPathAuthority.create(**{**fields, **changes})


def _change_set(db, execution_id) -> TaskExecutionChangeSet:
    return (
        db.query(TaskExecutionChangeSet).filter_by(task_execution_id=execution_id).one()
    )


def _workspace(execution_id: int) -> str:
    """The allocator's ``tasks/<project>/<TaskExecution>`` layout."""

    return f"/tasks/1/{execution_id}"


def _authority_error(attempt) -> list[str]:
    return [
        row["authority_error"]["code"]
        for row in attempt.metadata
        if row.get("authority_error")
    ]


def _accept(product, execution_id):
    return product.client.post(
        f"/api/v1/tasks/{product.task_id}/change-set/accept",
        json={"task_execution_id": execution_id},
    )


@pytest.mark.parametrize("first_outcome", ["failed", "completed"])
def test_second_attempt_with_the_same_plan_uses_its_own_authority(
    product, monkeypatch, first_outcome
):
    first = (
        product.candidate_rejected() if first_outcome == "failed" else product.attempt()
    )
    assert first.status == (
        TaskStatus.FAILED if first_outcome == "failed" else TaskStatus.DONE
    )
    history = {
        TaskCheckpoint: _rows(product.db, TaskCheckpoint),
        TaskExecution: _rows(product.db, TaskExecution, id=first.id),
        TaskExecutionChangeSet: _rows(
            product.db, TaskExecutionChangeSet, task_execution_id=first.id
        ),
    }

    used = []
    for module in (execution_loop, completion_coordinator, baseline_promotion_service):
        load = module.load_accepted_path_authority

        def spy(*args, _load=load, **kwargs):
            used.append(_load(*args, **kwargs))
            return used[-1]

        monkeypatch.setattr(module, "load_accepted_path_authority", spy)
    second = product.attempt()

    assert second.session_id == first.session_id and second.id != first.id
    assert second.status == TaskStatus.DONE, _authority_error(second)
    (_, old), (_, new) = _authority_rows(product.db, product.task_id)
    assert old.accepted_plan_identity == new.accepted_plan_identity
    assert old.workspace_identity.endswith(_workspace(first.id))
    assert new.workspace_identity.endswith(_workspace(second.id))
    # Execution and completion each resolved the second attempt's record.
    assert len(used) >= 2 and all(authority == new for authority in used)

    change_set = _change_set(product.db, second.id)
    assert change_set.target_path == new.workspace_identity
    assert change_set.review_decision["outcome"] == "hold_for_review"
    assert (product.workspace / "textkit/slug.py").read_text() == SLUG_SOURCE

    # The first attempt's records are byte-identical.
    ids = [row["id"] for row in history[TaskCheckpoint]]
    assert [
        row for row in _rows(product.db, TaskCheckpoint) if row["id"] in ids
    ] == history[TaskCheckpoint]
    assert _rows(product.db, TaskExecution, id=first.id) == history[TaskExecution]
    assert (
        _rows(product.db, TaskExecutionChangeSet, task_execution_id=first.id)
        == history[TaskExecutionChangeSet]
    )

    # The held candidate is publishable under the same authority.
    used.clear()
    response = _accept(product, second.id)
    assert response.status_code == 200, response.text
    assert used == [new]
    assert (product.workspace / "textkit/slug.py").read_text() != SLUG_SOURCE


def _drop_current(db, row, authority):
    db.delete(row)


def _add_conflict(db, row, authority):
    db.add(_rewrite(row, _with(authority, grants=authority.grants[:1])))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_drop_current, "authority_workspace_mismatch"),
        (_add_conflict, "authority_ambiguous"),
    ],
)
def test_execution_refuses_missing_or_conflicting_current_authority(
    product, monkeypatch, change, code
):
    """The first attempt's valid authority for the same Plan never substitutes."""

    assert product.candidate_rejected().status == TaskStatus.FAILED
    load = execution_loop.load_accepted_path_authority

    def altered(db, **kwargs):
        change(db, *_authority_rows(db, product.task_id)[-1])
        db.commit()
        return load(db, **kwargs)

    monkeypatch.setattr(execution_loop, "load_accepted_path_authority", altered)
    second = product.attempt()

    assert second.status == TaskStatus.FAILED
    assert _authority_error(second) == [code]
    change_set = _change_set(product.db, second.id)
    assert not change_set.modified_files and not change_set.added_files
    assert _accept(product, second.id).status_code == 409


def test_each_identity_is_still_required(product, monkeypatch):
    """Vary one identity at a time on the second attempt's real admission."""

    first = product.candidate_rejected()
    load = execution_loop.load_accepted_path_authority
    codes: dict[str, str | None] = {}

    def probe(db, **kwargs):
        def check(name, **changes):
            try:
                load(db, **{**kwargs, **changes})
                codes[name] = None
            except PathAuthorityError as exc:
                codes[name] = exc.code

        project_id = db.get(Task, product.task_id).project_id
        sibling = Task(project_id=project_id, title="other", description="other")
        session = SessionModel(project_id=project_id, name="other", status="pending")
        db.add_all([sibling, session])
        db.flush()
        check("current")
        check("plan", plan=kwargs["plan"][:1])
        check("workspace", workspace_identity=kwargs["workspace_identity"] + "0")
        check("task", task_id=sibling.id)
        check("session", session_id=session.id)
        check("execution", task_execution_id=kwargs["task_execution_id"] + 1)
        check("task_without_execution", task_id=sibling.id, task_execution_id=None)
        check("no_workspace", workspace_identity=None)
        # An identical duplicate write of this attempt stays harmless.
        row, authority = _authority_rows(db, product.task_id)[-1]
        duplicate = _rewrite(row, authority)
        db.add(duplicate)
        db.flush()
        check("duplicate")
        for extra in (duplicate, sibling, session):
            db.delete(extra)
        db.flush()
        return load(db, **kwargs)

    monkeypatch.setattr(execution_loop, "load_accepted_path_authority", probe)
    second = product.attempt()

    assert second.status == TaskStatus.DONE and second.id != first.id
    assert codes == {
        "current": None,
        "plan": "authority_plan_identity_mismatch",
        "workspace": "authority_workspace_mismatch",
        "task": "authority_execution_context_mismatch",
        "session": "authority_execution_context_mismatch",
        "execution": "authority_execution_context_mismatch",
        "task_without_execution": "authority_record_missing",
        "no_workspace": "authority_ambiguous",
        "duplicate": None,
    }


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_drop_current, "authority_workspace_mismatch"),
        (_add_conflict, "authority_ambiguous"),
    ],
)
def test_publication_refuses_missing_or_conflicting_attempt_authority(
    product, change, code
):
    assert product.candidate_rejected().status == TaskStatus.FAILED
    second = product.attempt()
    assert second.status == TaskStatus.DONE
    change(product.db, *_authority_rows(product.db, product.task_id)[-1])
    product.db.commit()

    response = _accept(product, second.id)

    assert response.status_code == 409 and code in response.text
    assert (product.workspace / "textkit/slug.py").read_text() == SLUG_SOURCE


class _Planner(_DeterministicProviderAdapter):
    """Reads both target files, then returns the same Plan again."""

    # Debug Repair therefore uses its own role runtime, as in production.
    runtime_configuration = SimpleNamespace(role="execution")

    async def execute_task(self, prompt, timeout_seconds=300, **kwargs):
        if "READ-ONLY DISCOVERY ONLY" not in prompt:
            return await super().execute_task(prompt, timeout_seconds, **kwargs)
        reads = [{"action": "read_file", "path": path} for path in (c4.SOURCE, c4.TEST)]
        step = [*reads, {"action": "stop"}][min(len(self.calls), 2)]
        self.calls.append({"kind": "discovery", "prompt": prompt})
        return {"status": "completed", "output": json.dumps(step)}


def test_contained_repair_stays_bound_to_the_second_attempt(
    c2_env, host, no_network, no_local_step_execution, monkeypatch, db_session_factory
):
    """C2 route with C4 repair: attempt 1 runs a stored Plan, 2 plans it again."""

    plan = c4._te412_shaped_plan()
    plan[1]["ops"][0]["content"] = c4.WRONG_ADDED
    still_wrong = '    assert piles["B"] == [["A"]]\n'
    stale: list[str] = []
    owned: list[tuple[int, str]] = []

    def stale_first_attempt(_call):
        """While attempt 2 runs, act with attempt 1's identity and authority."""

        db = db_session_factory()
        try:
            executions = db.query(TaskExecution).order_by(TaskExecution.id).all()
            if len(executions) < 2:
                return
            old, new = executions
            context = SandboxExecutionContext(
                db=db,
                task_execution_id=old.id,
                session_id=old.session_id,
                task_id=old.task_id,
                session_instance_id=old.dispatch_session_instance_id,
            )
            with pytest.raises(SandboxAuthorityError) as refused:
                resolve_attempt_authority(context)
            stale.append(refused.value.reason)
            (_, old_authority), (_, new_authority) = _authority_rows(db, old.task_id)
            workspace = Path(new_authority.workspace_identity)
            before = (workspace / c4.TEST).read_bytes()
            with pytest.raises(
                SandboxLocalExecutionRefused, match="task_execution_not_running"
            ):
                ExecutorService.execute_file_ops(
                    workspace,
                    [c4.FIX],
                    accepted_path_authority=old_authority,
                    authority_check=lambda: None,
                    attempt_context=context,
                )
            assert (workspace / c4.TEST).read_bytes() == before
        finally:
            db.close()

    derive = execution_loop.derive_bounded_debug_repair_appended_tests

    def recorded(**kwargs):
        result = derive(**kwargs)
        assert list(result) == [c4.TEST]
        owned.append(
            (
                kwargs["task_execution_id"],
                kwargs["accepted_path_authority"].workspace_identity,
            )
        )
        return result

    provider = c4._FakeDebugRepairRuntime(
        [c4._repair(c4._replace(c4.WRONG, still_wrong)), c4._repair(c4.FIX)],
        on_invoke=stale_first_attempt,
    )
    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", 65536)
    monkeypatch.setattr(agent_runtime, "create_agent_runtime", lambda *a, **k: provider)
    planner = _Planner(plan)
    monkeypatch.setattr(worker, "create_agent_runtime", lambda *a, **k: planner)
    monkeypatch.setattr(
        execution_loop, "derive_bounded_debug_repair_appended_tests", recorded
    )
    monkeypatch.setattr(
        execution_loop, "_retrieve_debug_repair_knowledge", lambda *a: None
    )
    c4.c3b._eager_delivery(
        monkeypatch,
        db_session_factory,
        lambda: host(lambda request, _cancel: c4._run_contained(request)),
    )

    submitted = c4._submit_git_backed(db_session_factory, plan)
    db = db_session_factory()
    try:
        first = db.get(TaskExecution, submitted["task_execution_id"])
        assert first.status == TaskStatus.FAILED
        queued = queue_task_for_session(
            db, db.get(SessionModel, first.session_id), first.task_id
        )
        db.expire_all()
        second = db.get(TaskExecution, queued["task_execution_id"])

        assert second.status == TaskStatus.DONE, db.get(
            Task, first.task_id
        ).error_message
        (_, old), (_, new) = _authority_rows(db, first.task_id)
        assert old.accepted_plan_identity == new.accepted_plan_identity
        assert owned == [
            (first.id, old.workspace_identity),
            (second.id, new.workspace_identity),
        ]
        assert old.workspace_identity != new.workspace_identity
        assert stale == ["task_execution_not_running"]
        assert len(provider.prompts) == 2
        held = _change_set(db, second.id)
        assert held.review_decision["outcome"] == "hold_for_review"
        assert held.target_path == new.workspace_identity
    finally:
        db.close()
    assert "planner_or_execution_reasoning" in [call["kind"] for call in planner.calls]
    # Planning knowledge lookup tries loopback Qdrant; nothing else is contacted.
    assert all(
        kind == "connect" and address[0] in ("127.0.0.1", "::1") and address[1] == 6333
        for kind, address in no_network
    ), no_network
