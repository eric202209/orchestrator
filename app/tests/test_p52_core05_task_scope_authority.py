"""P52-CORE-05: a candidate without a Plan, from its scope to its publication.

Scratch database and disposable projects; no model and no Launcher. The saved
agent candidates and the contained runs are in the offline evidence of the
packet, not here.
"""

from __future__ import annotations

import json
import logging
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_active_user, get_current_user
from app.models import Project
from app.models import Session as SessionModel
from app.models import (
    SessionTask,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskStatus,
    User,
)
from app.services.execution.process_identity import current_process_start_identity
from app.services.orchestration.coordinators.completion_coordinator import (
    CompletionCoordinator,
)
from app.services.orchestration.execution.baseline_comparison import BaselineComparison
from app.services.orchestration.execution.runtime import (
    maybe_allocate_runtime_workspace,
    workspace_snapshot_key,
)
from app.services.orchestration.prompt_templates import OrchestrationState, StepResult
from app.services.orchestration.state.persistence import (
    load_accepted_path_authority,
    record_task_scope_authority,
)
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation import candidate_checks
from app.services.orchestration.validation.path_authority import PathAuthorityError
from app.services.orchestration.validation.validator import ValidatorService
from app.services.tasks.service import TaskService
from app.tests.test_p50_core20_canonical_review_publication_integrity import (
    db_session_factory,  # noqa: F401  file-backed, one connection per session
)

TEXT = "Areas are exact\n\n`area` returns width * height without rounding."
GOOD = "def area(width, height):\n    return width * height\n"
PROJECT = {
    "shapes/__init__.py": "",
    "shapes/area.py": "def area(width, height):\n    return round(width * height)\n",
    "shapes/other.py": "LIMIT = 3\n",
    "shapes/tests/helper.py": "",
    "scripts/tool.py": "",
    "setup.cfg": "[metadata]\nname = shapes\n",
    "README.md": "shapes\n",
    "tests/test_area.py": (
        "from shapes.area import area\n\n\n"
        "def test_area():\n    assert area(2, 3) == 6\n"
    ),
    "tests/test_other.py": "def test_other():\n    assert True\n",
}


class _NoModel:
    def get_backend_metadata(self):
        return {"backend": "none", "model_family": "none"}

    async def invoke_prompt(self, prompt, **_):
        return {"status": "completed", "output": "VERDICT: PASS"}

    execute_task = invoke_prompt


class Attempt:
    """A claimed attempt with a prepared workspace and no Plan."""

    def __init__(self, db, base: Path, text: str = TEXT):
        self.db, self.text = db, text
        self.root = base / "project"
        for name, content in PROJECT.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(content)
        if db.get(User, 1) is None:
            db.add(User(id=1, email="o@example.invalid", hashed_password="x"))
            db.commit()
        self.project = Project(name="p", workspace_path=str(self.root), user_id=1)
        db.add(self.project)
        db.commit()
        self.task = Task(
            project_id=self.project.id,
            title=text.splitlines()[0],
            description=text,
            status=TaskStatus.RUNNING,
        )
        self.session = SessionModel(
            project_id=self.project.id,
            name="s",
            status="running",
            is_active=True,
            execution_mode="manual",
            instance_id="1" * 32,
        )
        db.add_all([self.task, self.session])
        db.commit()
        self.link = SessionTask(
            session_id=self.session.id, task_id=self.task.id, status=TaskStatus.RUNNING
        )
        self.execution = TaskExecution(
            session_id=self.session.id,
            task_id=self.task.id,
            attempt_number=1,
            status=TaskStatus.RUNNING,
            dispatch_state="CLAIMED",
            dispatch_kind="ROOT",
            dispatch_session_instance_id=self.session.instance_id,
            dispatch_celery_task_id="2" * 32,
            dispatch_invocation={},
            dispatch_invocation_sha256="0" * 64,
            dispatch_lease_fence=1,
            dispatch_publish_attempts=1,
            worker_pid=os.getpid(),
            worker_hostname=socket.gethostname(),
            worker_process_start_identity=current_process_start_identity(os.getpid()),
        )
        db.add_all([self.link, self.execution])
        db.commit()
        self.service = TaskService(db)
        self.workspace = maybe_allocate_runtime_workspace(
            enabled=True,
            project_id=self.project.id,
            task_execution_id=self.execution.id,
            canonical_baseline_dir=self.root,
            executor="delegated",
            runtime_root=base / "runtime",
        ).path
        self.service.create_workspace_snapshot(
            self.project,
            self.workspace,
            snapshot_key=workspace_snapshot_key(self.task.id, self.execution.id),
            snapshot_root=self.workspace,
            preserve_project_root_rules=True,
        )

    def record(self, **changed):
        return record_task_scope_authority(
            self.db,
            **{
                "project": self.project,
                "task": self.task,
                "task_execution": self.execution,
                "project_root": self.root,
                "workspace": self.workspace,
                **changed,
            },
        )

    def load(self, plan=(), workspace=None):
        return load_accepted_path_authority(
            self.db,
            task_id=self.task.id,
            session_id=self.session.id,
            task_execution_id=self.execution.id,
            plan=list(plan),
            workspace_identity=str(workspace or self.workspace.resolve()),
        )

    def judge(self, authority, **change_set):
        """The Completion verdict on this workspace, without running checks."""

        change_set = {
            "added_files": [],
            "modified_files": [],
            "deleted_files": [],
            **change_set,
        }
        return ValidatorService.validate_task_completion(
            project_dir=self.workspace,
            plan=[],
            task_prompt=self.text,
            execution_profile="full_lifecycle",
            title=self.task.title,
            description=self.text,
            completion_evidence={
                "summary_generated": True,
                "execution_results_count": 1,
                "change_set": change_set,
            },
            accepted_path_authority=authority,
            require_accepted_path_authority=True,
        )

    def complete(self, status="success"):
        state = OrchestrationState(
            session_id=str(self.session.id),
            task_description=self.text,
            project_name="p",
            task_id=self.task.id,
            plan=[],
        )
        state._project_dir_override = str(self.workspace)
        state.execution_results = [
            StepResult(step_number=1, status=status, output="done", files_changed=[])
        ]
        outcome = CompletionCoordinator().complete_task(
            ctx=OrchestrationRunContext(
                db=self.db,
                session=self.session,
                project=self.project,
                task=self.task,
                session_task_link=self.link,
                session_id=self.session.id,
                task_id=self.task.id,
                prompt=self.text,
                timeout_seconds=600,
                execution_profile="full_lifecycle",
                validation_profile="implementation",
                runs_in_canonical_baseline=True,
                orchestration_state=state,
                runtime_service=_NoModel(),
                task_service=self.service,
                logger=logging.getLogger("core05"),
                emit_live=lambda *a, **k: None,
                error_handler=SimpleNamespace(),
                task_execution_id=self.execution.id,
                acceptance_task_prompt=self.text,
                claimed_session_instance_id=self.session.instance_id,
                runtime_workspace_used=True,
            )
        )
        self.verdict = state.validation_history[-1]
        self.change_set = self.service.get_task_execution_change_set(
            task_execution_id=self.execution.id
        )
        return outcome


@pytest.fixture
def attempt(db_session, tmp_path):
    return Attempt(db_session, tmp_path)


def _code(call) -> str:
    with pytest.raises(PathAuthorityError) as refusal:
        call()
    return refusal.value.code


# --------------------------------------------------------------- the record


def test_scope_is_the_projects_own_content_and_claims_no_plan(attempt):
    authority = attempt.record()

    assert [str(grant.path) for grant in authority.grants] == sorted(PROJECT)
    assert {g.grant_class.value for g in authority.grants} == {"existing_mutable"}
    assert authority.accepted_plan_identity is None
    stored = attempt.db.query(TaskCheckpoint).one()
    assert stored.checkpoint_type == "task_scope_authority"
    assert "plan" not in stored.state_snapshot
    assert attempt.load() == authority


def test_only_a_declared_file_may_be_deleted(db_session, tmp_path):
    attempt = Attempt(db_session, tmp_path, TEXT + "\n\nDelete: shapes/other.py\n")
    grants = {str(g.path): g.grant_class.value for g in attempt.record().grants}
    assert grants["shapes/other.py"] == "deletion_authorized"
    assert grants["shapes/area.py"] == "existing_mutable"


def test_scope_is_recorded_once_and_before_any_change(attempt):
    assert _code(lambda: attempt.record(workspace=attempt.root)) == (
        "task_scope_workspace_not_isolated"
    )
    target = attempt.workspace / "shapes/area.py"
    target.write_text(GOOD)
    assert _code(attempt.record) == "task_scope_workspace_already_changed"
    target.write_text(PROJECT["shapes/area.py"])
    attempt.record()
    assert _code(attempt.record) == "task_scope_already_recorded"


def test_scope_needs_a_running_attempt(attempt):
    attempt.execution.status = TaskStatus.CANCELLED
    assert _code(attempt.record) == "authority_execution_context_mismatch"


def test_scope_belongs_to_one_attempt_and_workspace(attempt, tmp_path):
    attempt.record()
    assert _code(lambda: attempt.load(workspace=tmp_path)) == (
        "authority_workspace_mismatch"
    )
    # A Plan never runs on the scope of an attempt that has none.
    assert _code(lambda: attempt.load(plan=[{"step_number": 1}])) == (
        "authority_record_missing"
    )
    attempt.execution = TaskExecution(
        session_id=attempt.session.id,
        task_id=attempt.task.id,
        attempt_number=2,
        status=TaskStatus.RUNNING,
    )
    attempt.db.add(attempt.execution)
    attempt.db.commit()
    assert _code(attempt.load) == "authority_record_missing"


@pytest.mark.parametrize("field", ["grants", "workspace_identity", "project_id"])
def test_altered_record_never_loads(attempt, field):
    attempt.record()
    stored = attempt.db.query(TaskCheckpoint).one()
    payload = json.loads(stored.state_snapshot)
    payload[field] = {"grants": payload["grants"][:1], "project_id": 7}.get(field, "/x")
    stored.state_snapshot = json.dumps(payload)
    attempt.db.commit()
    assert _code(attempt.load) == "authority_identity_mismatch"


# --------------------------------------------------------------- completion

NO_SOURCE = "No core implementation source files were produced"


def test_changed_source_is_the_evidence_not_a_named_file(attempt):
    authority = attempt.record()

    changed = attempt.judge(authority, modified_files=["shapes/area.py"])
    assert changed.accepted and NO_SOURCE not in changed.reasons
    # The tests to run follow the change, not the permission.
    assert changed.details["verification_scope"] == ["shapes/area.py"]

    attempt.text += " It is in shapes/area.py."
    unchanged = attempt.judge(authority)
    assert unchanged.status == "rejected" and NO_SOURCE in unchanged.reasons


@pytest.mark.parametrize(
    "change",
    [
        {"modified_files": [".env"]},
        {"modified_files": ["shapes/new.py"]},
        {"added_files": ["shapes/area.py"]},
        {"added_files": [".github/ci.yml"]},
        {"added_files": ["venv/new.py"]},
        {"deleted_files": ["shapes/other.py"]},
    ],
)
def test_changes_outside_the_scope_are_refused_by_name(attempt, change):
    verdict = attempt.judge(
        attempt.record(), **{"modified_files": ["shapes/area.py"], **change}
    )
    assert verdict.status == "rejected"
    assert "candidate_observed_scope_outside_accepted_authority" in {
        finding.rule_id for finding in verdict.findings
    }


@pytest.mark.parametrize("relation", ["established", "relevant"])
@pytest.mark.parametrize("new", [(), ("tests/test_area.py::test_area",)])
def test_older_failures_are_named_and_new_ones_still_fail(
    monkeypatch, tmp_path, relation, new
):
    from app.services.orchestration.execution import (
        baseline_comparison,
        sandbox_gateway,
    )

    known = "tests/test_area.py::test_known"
    found = BaselineComparison("same_failures", new=new, **{relation: (known,)})
    monkeypatch.setattr(
        sandbox_gateway, "current_sandbox_execution_context", lambda: object()
    )
    monkeypatch.setattr(sandbox_gateway, "sandbox_c2_mode_enabled", lambda: True)
    monkeypatch.setattr(
        sandbox_gateway, "sandbox_pytest_arguments", lambda *_: ["tests/test_area.py"]
    )
    monkeypatch.setattr(
        baseline_comparison, "compare_with_original_project", lambda *a, **k: found
    )

    def left(**options):
        return candidate_checks._compared_failures(tmp_path, "", "", **options)

    # With a Plan: only what the change cannot have caused.
    assert left()["left_to_review"] is not (bool(new) or relation == "relevant")
    kept = left(always_reviewed=True)
    assert kept["left_to_review"] is not bool(new)
    # Either way the reviewer reads which failures are new and which are old.
    assert known in kept["summary"]


# ---------------------------------------------------- review and publication


@pytest.mark.parametrize("status", ["success", "failed"])
def test_every_candidate_waits_for_an_approval_of_its_content(
    attempt, api_app, db_session_factory, monkeypatch, status  # noqa: F811
):
    from app.config import settings

    monkeypatch.setattr(settings, "WORKSPACE_REVIEW_POLICY", "auto_publish_all")
    attempt.record()
    (attempt.workspace / "shapes/area.py").write_text(GOOD)
    attempt.db.commit()

    assert attempt.complete(status)["status"] == "completed"

    review = attempt.change_set["review_decision"]
    assert review["held_for_review"] and not review["publication_eligible"]
    assert review["reason"] == "task_scope_requires_review"
    assert review["verification_insufficient"]
    evidence = attempt.verdict["details"]["validation_evidence"]
    assert evidence["task_behavior_verification"]["status"] == (
        "verification_failed" if status == "failed" else "existing_tests_only"
    )
    published = attempt.root / "shapes/area.py"
    approval = {
        "approved_by": "o@example.invalid",
        "task_execution_id": attempt.execution.id,
        "candidate_delta_identity": review["candidate_validation"][
            "candidate_identity"
        ],
    }

    def publish(approval):
        return attempt.service.promote_change_set_into_baseline(
            attempt.project, attempt.task, attempt.change_set, approval=approval
        )

    assert _code(lambda: publish(None)) == "publication_approval_required"
    for other in ({"task_execution_id": 99}, {"candidate_delta_identity": "sha256:0"}):
        assert _code(lambda: publish({**approval, **other})) == (
            "publication_approval_mismatch"
        )
    assert published.read_text() == PROJECT["shapes/area.py"]

    actor = attempt.db.get(User, 1)
    for dependency in (get_current_user, get_current_active_user):
        api_app.dependency_overrides[dependency] = lambda: actor
    response = TestClient(api_app).post(
        f"/api/v1/tasks/{attempt.task.id}/change-set/accept",
        json={"task_execution_id": attempt.execution.id},
    )
    assert response.status_code == 200, response.text
    assert published.read_text() == GOOD
