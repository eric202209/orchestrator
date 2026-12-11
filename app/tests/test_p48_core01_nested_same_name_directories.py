"""P48-CORE-01: a folder named like its parent is not a candidate defect.

The retired rule refused every Task in a repository that already held an
``x/x`` source folder, at Completion and again at publication. These tests run
the real Completion coordinator, validator, Change Set builder and publication
against a synthetic repository; only provider answers and the detected
verification command are replaced.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import (
    Project,
    SessionTask,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskStatus,
)
from app.models import Session as SessionModel
from app.services.orchestration.coordinators.completion_coordinator import (
    CompletionCoordinator,
)
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.prompt_templates import OrchestrationState, StepResult
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.tasks.service import TaskService

TARGET = "src/app.py"
BEFORE = "def total(a, b):\n    return a - b\n"
AFTER = "def total(a, b):\n    return a + b\n"
NESTED = "examples/complex/complex/cli.py"
PROMPT = "Correct total in src/app.py so that it adds its arguments"


class _Runtime:
    async def execute_task(self, prompt, timeout_seconds=None):
        if "independent QA evaluator" in prompt:
            return {"status": "completed", "output": "VERDICT: PASS"}
        return {"output": "Corrected total"}

    def get_backend_metadata(self):
        return {"backend": "fake", "model_family": "test"}


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run_completion(db, tmp_path, monkeypatch, *, candidate, snapshot=True):
    """Complete one Task whose accepted Plan may change only ``TARGET``."""

    root = tmp_path / "project"
    workspace = root / "task-work"
    baseline = {
        TARGET: BEFORE,
        NESTED: "def cli():\n    return 0\n",
        "tests/test_app.py": (
            "from src.app import total\n\n\n"
            "def test_total():\n    assert total(1, 2) == 3\n"
        ),
    }
    for directory in (root, workspace):
        for relative, text in baseline.items():
            _write(directory, relative, text)

    project = Project(name="P48 nested", workspace_path=str(root))
    db.add(project)
    db.flush()
    session = SessionModel(
        project_id=project.id,
        name="P48 nested",
        status="running",
        is_active=True,
        execution_mode="manual",
        instance_id="p48-core-01",
    )
    task = Task(
        project_id=project.id,
        title="Correct total",
        status=TaskStatus.RUNNING,
        task_subfolder="task-work",
    )
    db.add_all([session, task])
    db.flush()
    link = SessionTask(
        session_id=session.id, task_id=task.id, status=TaskStatus.RUNNING
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    db.add_all([link, execution])
    db.flush()

    plan = [
        {
            "step_number": 1,
            "description": "Correct total",
            "commands": [],
            "verification": "python -m pytest tests/test_app.py",
            "rollback": None,
            "expected_files": [TARGET],
            "ops": [{"op": "write_file", "path": TARGET, "content": AFTER}],
        }
    ]
    task.steps = json.dumps(plan)
    authority = AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan),
        workspace_identity=str(workspace.resolve()),
        maximum_scope_digest="0" * 64,
        grants=[
            PathGrant(
                path=declare(TARGET),
                grant_class=GrantClass.EXISTING_MUTABLE,
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash=hashlib.sha256(BEFORE.encode()).hexdigest(),
            )
        ],
    )
    db.add(
        TaskCheckpoint(
            task_id=task.id,
            session_id=session.id,
            checkpoint_type="validation_plan",
            state_snapshot=json.dumps(
                {
                    "stage": "plan",
                    "status": "accepted",
                    "details": {"accepted_path_authority": authority.to_dict()},
                }
            ),
        )
    )
    db.commit()

    service = TaskService(db)
    if snapshot:
        # The real pre-run snapshot puts a second copy of the x/x folder in .agent.
        result = service.create_workspace_snapshot(
            project,
            workspace,
            snapshot_key=workspace_snapshot_key(task.id, execution.id),
            snapshot_root=workspace,
        )
        assert (Path(result["snapshot_path"]) / NESTED).is_file()
    for relative, text in candidate.items():
        _write(workspace, relative, text)

    state = OrchestrationState(
        session_id=str(session.id),
        task_description=PROMPT,
        project_name=project.name,
        task_id=task.id,
        plan=plan,
    )
    state._project_dir_override = str(workspace)
    # Only the planned file is reported, whatever the workspace really holds.
    state.execution_results = [
        StepResult(
            step_number=1, status="success", output="edited", files_changed=[TARGET]
        )
    ]
    ctx = OrchestrationRunContext(
        db=db,
        session=session,
        project=project,
        task=task,
        session_task_link=link,
        session_id=session.id,
        task_id=task.id,
        prompt=PROMPT,
        timeout_seconds=120,
        execution_profile="full_lifecycle",
        validation_profile="implementation",
        runs_in_canonical_baseline=True,
        orchestration_state=state,
        runtime_service=_Runtime(),
        task_service=service,
        logger=logging.getLogger("p48-core-01"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=SimpleNamespace(),
        task_execution_id=execution.id,
        restore_workspace_snapshot_if_needed=lambda reason: None,
    )

    ctx.runtime_workspace_used = True  # publish the captured Change Set

    verdicts = []
    for name in ("validate_task_completion", "validate_baseline_publish"):
        original = getattr(ValidatorService, name)

        def record(*args, _original=original, **kwargs):
            verdicts.append(_original(*args, **kwargs))
            return verdicts[-1]

        monkeypatch.setattr(ValidatorService, name, record)
    flow = "app.services.orchestration.phases.completion_flow."
    monkeypatch.setattr(
        flow + "_detect_completion_verification_command",
        lambda project_dir: (None, None),
    )
    monkeypatch.setattr(
        flow + "get_effective_workspace_review_policy",
        lambda *args, **kwargs: "auto_publish_all",
    )
    repairs = []
    monkeypatch.setattr(
        flow + "_attempt_completion_repair",
        lambda **kwargs: repairs.append(kwargs)
        or {"status": "skipped", "reason": "test"},
    )
    outcome = CompletionCoordinator().complete_task(
        ctx=ctx,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        save_orchestration_checkpoint_fn=lambda *args, **kwargs: None,
    )
    return SimpleNamespace(
        outcome=outcome, verdicts=verdicts, repairs=repairs, root=root, task=task
    )


def test_preexisting_nested_directory_does_not_refuse_completion_or_publication(
    db_session, tmp_path, monkeypatch
):
    run = _run_completion(db_session, tmp_path, monkeypatch, candidate={TARGET: AFTER})

    reasons = [reason for verdict in run.verdicts for reason in verdict.reasons]
    assert run.outcome["status"] == "completed", (run.outcome, reasons)
    assert run.task.status == TaskStatus.DONE
    assert run.repairs == []
    publications = [v for v in run.verdicts if v.stage == "baseline_publish"]
    assert len(publications) == 2  # before and after the files are copied
    assert all(verdict.accepted for verdict in run.verdicts)
    assert not any("nested duplicate" in reason for reason in reasons)
    assert ".agent" not in json.dumps(run.verdicts[0].details["workspace_consistency"])
    assert (run.root / TARGET).read_text(encoding="utf-8") == AFTER


@pytest.mark.parametrize(
    "unplanned", ["api/api/handlers.py", "wrapper/src/app.py", "src/src/app.py"]
)
def test_unplanned_nested_candidate_file_is_still_refused(
    db_session, tmp_path, monkeypatch, unplanned
):
    run = _run_completion(
        db_session,
        tmp_path,
        monkeypatch,
        candidate={TARGET: AFTER, unplanned: "VALUE = 1\n"},
    )

    assert run.outcome["status"] != "completed"
    assert run.verdicts[0].status == "rejected"
    assert run.verdicts[0].details["candidate_authority_invariant_failed"] is True
    assert any(unplanned in reason for reason in run.verdicts[0].reasons)
    assert (run.root / TARGET).read_text(encoding="utf-8") == BEFORE


def test_missing_prerun_snapshot_is_still_refused(db_session, tmp_path, monkeypatch):
    run = _run_completion(
        db_session, tmp_path, monkeypatch, candidate={TARGET: AFTER}, snapshot=False
    )

    assert run.outcome["status"] != "completed"
    assert run.verdicts[0].status == "rejected"
    assert run.verdicts[0].details["candidate_authority_invariant_failed"] is True
    assert (run.root / TARGET).read_text(encoding="utf-8") == BEFORE


def test_unavailable_change_set_is_still_unknown(db_session, tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("snapshot unreadable")

    monkeypatch.setattr(TaskService, "build_task_execution_change_set", unavailable)
    run = _run_completion(db_session, tmp_path, monkeypatch, candidate={TARGET: AFTER})

    assert run.outcome["status"] != "completed"
    assert run.verdicts[0].status == "unknown"
    assert (run.root / TARGET).read_text(encoding="utf-8") == BEFORE


def test_output_misplaced_below_the_root_is_still_reported(tmp_path):
    """The check that compares the Plan's files with the workspace owns this."""

    _write(tmp_path, "wrapper/app.py", AFTER)
    verdict = ValidatorService.validate_task_completion(
        project_dir=tmp_path,
        plan=[
            {
                "step_number": 1,
                "commands": [],
                "verification": "python -m py_compile app.py",
                "expected_files": ["app.py"],
            }
        ],
        task_prompt="Implement total in app.py",
        execution_profile="full_lifecycle",
        workspace_consistency=TaskService(None).analyze_workspace_consistency(tmp_path),
    )

    assert not verdict.accepted
    assert verdict.details["nested_expected_file_matches"] == {"wrapper": ["app.py"]}


def test_planning_review_text_is_unchanged(tmp_path):
    """The advisory Planning line is kept as it was; it decides nothing."""

    _write(tmp_path, NESTED, "VALUE = 1\n")
    _write(tmp_path, "docs/docs/readme.md", "no source\n")
    service = TaskService(None)

    review = service.review_existing_workspace(
        project=None, current_task=None, target_dir=tmp_path
    )

    assert (
        "- nested duplicate task directories detected: examples/complex/complex"
        in review["summary"].splitlines()
    )
    assert service.analyze_workspace_consistency(tmp_path)["issues"] == []
    shutil.rmtree(tmp_path / "examples/complex/complex")
    assert "nested duplicate" not in str(
        service.review_existing_workspace(
            project=None, current_task=None, target_dir=tmp_path
        )
    )
