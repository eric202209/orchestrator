from __future__ import annotations

import json
import logging
import ast
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

from app.services.agents.agent_backends import get_backend_descriptor
from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.error_handler import error_handler
from app.services.orchestration.diagnostics.debug_feedback import (
    build_bounded_debug_repair_prompt,
    build_bounded_debug_repair_observability,
    build_debug_feedback_envelope,
    classify_debug_failure,
    normalize_bounded_debug_repair_payload,
    normalize_bounded_debug_repair_payload_detailed,
    normalize_diff_scoped_compliance_retry_command_list,
    persist_debug_feedback_envelope,
)
from app.services.orchestration.diagnostics.diff_capsule import build_diff_capsule
from app.services.orchestration.diagnostics.evidence_capsule import (
    collect_workspace_evidence,
    infer_missing_python_module_target,
)
from app.services.orchestration.reporting.decision_timeline import (
    get_session_decision_timeline_payload,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.phases import execution_loop as execution_loop_module
from app.services.orchestration.phases.execution_loop import (
    _bounded_debug_repair_source_edit_context,
    _bounded_debug_repair_stale_replace_issues,
    _build_bounded_debug_repair_stale_replace_correction_prompt,
    _debug_repair_output_excerpt,
    _debug_repair_materially_changes_source_or_tests,
    _execute_simple_verification_step,
    _is_simple_verification_command,
    _is_low_value_weak_verifier_command_fix,
    _is_weak_completion_verifier_failure,
    _mark_bounded_debug_repair_timeout_if_applicable,
    _is_read_only_inspection_command,
    _same_simple_verification_command,
)
from app.services.orchestration.state.persistence import (
    read_orchestration_events,
    read_orchestration_state_snapshots,
)
from app.services.workspace.control_state_paths import control_state_of
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.prompt_templates import OrchestrationState
from app.services.workspace.checkpoint_service import CheckpointService
from app.tests.phase33c4_test_helpers import (
    execute_step_loop_with_observed_baselines,
    executor_test_authority,
)


def _seed_execution(db_session, tmp_path):
    project_dir = tmp_path / "phase7f-project"
    project_dir.mkdir()
    project = Project(name="Phase 7F Project", workspace_path=str(project_dir))
    db_session.add(project)
    db_session.flush()
    session = SessionModel(
        project_id=project.id,
        name="Phase 7F Session",
        description="debug feedback test",
        status="stopped",
        is_active=False,
        execution_mode="manual",
    )
    task = Task(
        project_id=project.id,
        title="Debug feedback task",
        status=TaskStatus.FAILED,
        task_subfolder="task-debug",
    )
    db_session.add_all([session, task])
    db_session.flush()
    db_session.add(
        SessionTask(
            session_id=session.id,
            task_id=task.id,
            status=TaskStatus.FAILED,
        )
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.FAILED,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )
    db_session.add(execution)
    db_session.commit()
    db_session.refresh(project)
    db_session.refresh(session)
    db_session.refresh(task)
    db_session.refresh(execution)
    return project_dir, project, session, task, execution


def test_phase7f_source_step_timeout_gets_non_retry_marker():
    error = TimeoutError("Task timed out after 180s")

    _mark_bounded_debug_repair_timeout_if_applicable(
        error,
        debug_prompt_mode="phase7f_bounded_debug_repair",
        debug_failure_class="source_step_validation",
    )

    diagnostics = error.runtime_diagnostics
    assert diagnostics["failure_phase"] == "debug_repair"
    assert diagnostics["debug_prompt_mode"] == "phase7f_bounded_debug_repair"
    assert (
        diagnostics["debug_prompt_mode_architecture"]
        == "bounded_execution_debug_repair"
    )
    assert diagnostics["debug_failure_class"] == "source_step_validation"
    assert diagnostics["phase7f_bounded_debug_timeout"] is True
    assert diagnostics["bounded_execution_debug_repair_timeout"] is True
    assert diagnostics["timed_out"] is True


def test_non_phase7f_timeout_does_not_get_non_retry_marker():
    error = TimeoutError("Task timed out after 180s")

    _mark_bounded_debug_repair_timeout_if_applicable(
        error,
        debug_prompt_mode="legacy_debugging",
        debug_failure_class="source_step_validation",
    )

    assert not hasattr(error, "runtime_diagnostics")


def test_bounded_debug_repair_helpers_handle_source_context_and_stale_ops(tmp_path):
    target = tmp_path / "src" / "demo.py"
    target.parent.mkdir()
    target.write_text("VALUE = 1\n", encoding="utf-8")
    ops = [
        {
            "op": "replace_in_file",
            "path": "src/demo.py",
            "old": "VALUE = 2",
            "new": "VALUE = 3",
        }
    ]
    step = {"ops": ops}
    envelope = SimpleNamespace(changed_files=["src/demo.py"])

    assert _bounded_debug_repair_source_edit_context(step, envelope) is True
    assert "secret=<redacted>" in _debug_repair_output_excerpt(
        "```json\nsecret=abc\n```"
    )
    assert _bounded_debug_repair_stale_replace_issues(ops, tmp_path)


def test_bounded_debug_repair_stale_replace_prompt_includes_current_excerpt():
    debug_data = {"fix_type": "ops_fix", "ops": []}
    stale_issues = [
        {
            "index": 0,
            "path": "src/demo.py",
            "old": "missing",
            "reason": "old_text_not_found",
            "current_excerpt": "VALUE = 1\n",
        }
    ]

    prompt = _build_bounded_debug_repair_stale_replace_correction_prompt(
        debug_data=debug_data,
        stale_issues=stale_issues,
    )
    assert "current file excerpt" in prompt
    assert "VALUE = 1" in prompt


class _FakeRuntime:
    # Stands in for a runtime that executes the step's commands itself, so it
    # declares the tool-capable agent topology (Phase 40C-2: a no-tools runtime
    # is never asked to run a command).
    backend_descriptor = get_backend_descriptor("local_openclaw")

    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []
        self.kwargs = []

    async def execute_task(self, prompt, timeout_seconds=None, **kwargs):
        self.prompts.append(str(prompt))
        self.kwargs.append({"timeout_seconds": timeout_seconds, **kwargs})
        if not self.responses:
            raise AssertionError("Fake runtime received unexpected prompt")
        response = self.responses.pop(0)
        if callable(response):
            response = response()
        return dict(response)

    def reports_context_overflow(self, result):
        return False

    def get_backend_metadata(self):
        return {"backend": "fake", "model_family": "test"}


class _FakeDebugRepairRuntime:
    # Role-owned DEBUG_REPAIR runtime (P42-V17-N): a no-tools backend reached
    # only through ``invoke_prompt``; it has no ``execute_task``.
    backend_descriptor = get_backend_descriptor("openai_chat_completions")

    def __init__(self, responses, *, on_invoke=None):
        self.responses = list(responses)
        self.prompts = []
        self.options = []
        self.on_invoke = on_invoke

    async def invoke_prompt(self, prompt, **kwargs):
        self.prompts.append(str(prompt))
        self.options.append(kwargs.get("invocation_options"))
        if self.on_invoke is not None:
            self.on_invoke(len(self.prompts))
        if not self.responses:
            raise AssertionError("Fake debug runtime received unexpected prompt")
        return dict(self.responses.pop(0))


def _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime):
    """Route DEBUG_REPAIR through ``debug_runtime`` the way production does."""

    from app.services.agents import agent_runtime

    runtime.runtime_configuration = SimpleNamespace(role="execution")
    roles = []

    def _create(db, session_id, task_id, *, role, **_kwargs):
        roles.append(role)
        return debug_runtime

    monkeypatch.setattr(agent_runtime, "create_agent_runtime", _create)
    return roles


def _extract_structured_text(value):
    if isinstance(value, dict):
        return value.get("output", json.dumps(value))
    return str(value or "")


def _normalize_step(raw_step, project_dir, logger_obj, step_number):
    return dict(raw_step)


def _retry_time_steps(ctx, step_index):
    """Steps journaled when a debug fix was applied, just before the retry.

    P41-PRODUCT-04: after the retried step succeeds, the in-memory Plan is
    restored to the accepted step, so the repair that actually ran is read
    from the append-only state snapshot journal written on ``retrying_step``.
    """

    events = {
        event["event_id"]: event
        for event in read_orchestration_events(
            control_state_of(ctx.orchestration_state), ctx.session_id, ctx.task_id
        )
    }
    steps = []
    for snapshot in read_orchestration_state_snapshots(
        control_state_of(ctx.orchestration_state), ctx.session_id, ctx.task_id
    ):
        details = (events.get(snapshot.get("related_event_id")) or {}).get(
            "details"
        ) or {}
        if (
            snapshot.get("trigger") == "phase_finished"
            and details.get("status") == "retrying_step"
            and details.get("step_index") == step_index + 1
        ):
            steps.append(snapshot["plan_steps"][step_index])
    return steps


def _make_run_context(
    db_session,
    tmp_path,
    *,
    runtime,
    used_debug_repair=False,
    expected_files=None,
    step_overrides=None,
):
    project_dir, project, session, task, execution = _seed_execution(
        db_session, tmp_path
    )
    session.status = "running"
    session.is_active = True
    task.status = TaskStatus.RUNNING
    task.current_step = 0
    link = (
        db_session.query(SessionTask)
        .filter(SessionTask.session_id == session.id, SessionTask.task_id == task.id)
        .one()
    )
    link.status = TaskStatus.RUNNING
    db_session.commit()
    step = {
        "step_number": 1,
        "description": "Run tests",
        "commands": ["pytest tests/test_demo.py"],
        "verification": "",
        "rollback": None,
        "expected_files": list(expected_files or []),
    }
    if step_overrides:
        step.update(step_overrides)
    state = OrchestrationState(
        session_id=str(session.id),
        task_description="Run a pytest-backed repair task",
        project_name=project.name,
        project_context="",
        task_id=task.id,
        plan=[step],
        reasoning_artifact={
            "intent": "Run tests and repair a simple runtime failure",
            "workspace_facts": [f"project_dir={project_dir}"],
            "planned_actions": ["Run tests"],
            "verification_plan": ["Verify the repaired command passes"],
        },
    )
    state._project_dir_override = str(project_dir)
    authority = executor_test_authority(
        project_dir,
        list(step.get("ops") or []),
        plan=state.plan,
        existing_paths=[
            path
            for path in (expected_files or [])
            if path
            not in {
                str(operation.get("path") or "")
                for operation in (step.get("ops") or [])
                if isinstance(operation, dict)
                and str(operation.get("op") or "") in {"write_file", "append_file"}
            }
        ],
    )
    db_session.add(
        TaskCheckpoint(
            session_id=session.id,
            task_id=task.id,
            checkpoint_type="validation_plan",
            description="plan:accepted",
            state_snapshot=json.dumps(
                {
                    "stage": "plan",
                    "status": "accepted",
                    "details": {"accepted_path_authority": authority.to_dict()},
                }
            ),
        )
    )
    db_session.flush()
    if used_debug_repair:
        state.debug_repair_task_execution_ids = [execution.id]
    ctx = OrchestrationRunContext(
        db=db_session,
        session=session,
        project=project,
        task=task,
        session_task_link=link,
        session_id=session.id,
        task_id=task.id,
        prompt="Run the tests and repair the failing import.",
        timeout_seconds=120,
        execution_profile="test_only",
        validation_profile="verification",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=runtime,
        task_service=SimpleNamespace(),
        logger=logging.getLogger("phase7f-test"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=error_handler,
        task_execution_id=execution.id,
        restore_workspace_snapshot_if_needed=lambda reason: None,
    )
    return ctx, execution


def test_simple_node_verification_matches_equivalent_quote_escaping():
    command = (
        'node -e "const fs=require(\'fs\'); const files=[\\"README.md\\"]; '
        'for (const p of files) { if (!fs.existsSync(p)) process.exit(1); }"'
    )
    verification = (
        'node -e "const fs=require(\'fs\'); const files=[\\"README.md\\"]; '
        'for (const p of files) { if (!fs.existsSync(p)) process.exit(1); }"'
    )

    assert _same_simple_verification_command(command, verification)


def test_simple_node_verification_allows_javascript_boolean_operators():
    verification = (
        "node -e \"const fs=require('fs'); const c=fs.readFileSync('styles.css','utf8'); "
        "if(!c.includes('margin: 0') || !c.includes('color: #333')) process.exit(1)\""
    )

    assert _is_simple_verification_command(verification)


def test_read_only_inspection_allows_sorted_rg_file_listing():
    assert _is_read_only_inspection_command("rg --files . | sort")


def test_simple_verification_executes_stronger_single_command(tmp_path):
    (tmp_path / "styles.css").write_text(
        "body {\n  margin: 0;\n}\n\nh1 {\n  color: #333;\n}\n",
        encoding="utf-8",
    )
    command = (
        "node -e \"const fs=require('fs'); const content=fs.readFileSync('styles.css','utf8'); "
        "if(!content.includes('body') || !content.includes('margin: 0') || "
        "!content.includes('h1') || !content.includes('color: #333')) process.exit(1);\""
    )
    verification = "node -e \"const fs=require('fs'); if(!fs.existsSync('styles.css')) process.exit(1)\""

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=[command],
        verification_command=verification,
    )

    assert result is not None
    assert result["status"] == "completed", result


def test_structured_write_file_safe_open_read_verification_runs_locally(
    db_session, tmp_path
):
    command = (
        "python -c \"import sys; sys.exit(0 if 'import argparse' in "
        "open('src/small_cli/cli.py').read() else 1)\""
    )
    runtime = _FakeRuntime([])
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/small_cli/cli.py"],
        step_overrides={
            "description": "Add the --uppercase option to the CLI",
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/small_cli/cli.py",
                    "content": "import argparse\n",
                }
            ],
            "commands": [command],
            "verification": command,
        },
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert runtime.prompts == []
    assert ctx.orchestration_state.current_step_index == 1


def test_structured_write_file_compileall_verification_runs_locally(
    db_session, tmp_path
):
    command = "python -m compileall src/pkg/a.py"
    runtime = _FakeRuntime([])
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/pkg/a.py"],
        step_overrides={
            "description": "Write Python source and compile it",
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/pkg/a.py",
                    "content": "VALUE = 1\n",
                }
            ],
            "commands": [command],
            "verification": command,
        },
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert runtime.prompts == []
    assert ctx.orchestration_state.current_step_index == 1


def test_compileall_accepts_multiple_relative_python_files(tmp_path):
    pkg = tmp_path / "src" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "a.py").write_text("A = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("B = 2\n", encoding="utf-8")

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=["python -m compileall src/pkg/a.py src/pkg/b.py"],
        verification_command="python -m compileall src/pkg/a.py src/pkg/b.py",
    )

    assert result is not None
    assert result["status"] == "completed", result


def test_compileall_accepts_python3_package_directory(tmp_path):
    pkg = tmp_path / "src" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "module.py").write_text("VALUE = 1\n", encoding="utf-8")

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=["python3 -m compileall src/pkg"],
        verification_command="python3 -m compileall src/pkg",
    )

    assert result is not None
    assert result["status"] == "completed", result


def test_compileall_rejects_absolute_paths(tmp_path):
    target = tmp_path / "src" / "pkg" / "a.py"
    target.parent.mkdir(parents=True)
    target.write_text("A = 1\n", encoding="utf-8")

    assert not _is_simple_verification_command(
        f"python -m compileall {target}", project_dir=tmp_path
    )


def test_compileall_rejects_parent_traversal(tmp_path):
    assert not _is_simple_verification_command(
        "python -m compileall ../outside.py", project_dir=tmp_path
    )


def test_compileall_rejects_shell_operators_pipes_redirects_and_semicolons(tmp_path):
    commands = [
        "python -m compileall src/pkg/a.py | cat",
        "python -m compileall src/pkg/a.py > out.txt",
        "python -m compileall src/pkg/a.py; echo done",
        "python -m compileall src/pkg/a.py && echo done",
        "python -m compileall src/pkg/a.py || echo done",
    ]

    for command in commands:
        assert not _is_simple_verification_command(command, project_dir=tmp_path)


def test_compileall_rejects_flags_and_options(tmp_path):
    pkg = tmp_path / "src" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "a.py").write_text("A = 1\n", encoding="utf-8")

    assert not _is_simple_verification_command(
        "python -m compileall -d /tmp src/pkg/a.py", project_dir=tmp_path
    )


def test_structured_ops_compileall_without_declared_verification_skips_runtime(
    db_session, tmp_path
):
    command = (
        "python -m compileall "
        "src/medium_cli/cli.py src/medium_cli/store.py src/medium_cli/summary.py"
    )
    runtime = _FakeRuntime([])
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=[
            "src/medium_cli/cli.py",
            "src/medium_cli/store.py",
            "src/medium_cli/summary.py",
        ],
        step_overrides={
            "description": "Write medium CLI source and compile it",
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/medium_cli/cli.py",
                    "content": "def main():\n    return 0\n",
                },
                {
                    "op": "write_file",
                    "path": "src/medium_cli/store.py",
                    "content": "ITEMS = []\n",
                },
                {
                    "op": "write_file",
                    "path": "src/medium_cli/summary.py",
                    "content": "def summarize(items):\n    return len(items)\n",
                },
            ],
            "commands": [command],
            "verification": "",
        },
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert runtime.prompts == []
    assert ctx.orchestration_state.current_step_index == 1


def test_phase7f_classifies_runtime_failures():
    assert (
        classify_debug_failure(stderr="ModuleNotFoundError: No module named 'main'")
        == "module_not_found"
    )
    assert (
        classify_debug_failure(stderr="SyntaxError: invalid syntax") == "syntax_error"
    )
    assert (
        classify_debug_failure(
            failed_command="pytest tests/test_api.py",
            stdout="FAILED tests/test_api.py::test_status - AssertionError",
        )
        == "pytest_failure"
    )
    assert (
        classify_debug_failure(
            stderr=(
                "============================= test session starts "
                "==============================\n"
                "platform linux -- Python 3.12.3, pytest-9.0.3, pluggy-1.6.0\n"
                "rootdir: /tmp/project\n"
                "plugins: asyncio-1.3.0"
            )
        )
        == "pytest_failure"
    )
    assert classify_debug_failure(stderr="AssertionError: boom") == (
        "runtime_assertion_failure"
    )
    assert (
        classify_debug_failure(
            failed_command="pnpm test",
            stderr="sh: 1: vitest: not found",
        )
        == "missing_dependency"
    )
    assert (
        classify_debug_failure(
            stderr=(
                "Step verification command failed (`node -e \"readFileSync('index')\"`): "
                "Error: ENOENT: no such file or directory, open 'index'"
            )
        )
        == "completion_validation_failed"
    )


def test_debug_feedback_envelope_persists_log_metadata_and_event(db_session, tmp_path):
    project_dir, _project, session, task, execution = _seed_execution(
        db_session, tmp_path
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=execution.id,
        task_id=task.id,
        step_index=2,
        failure_phase="execution",
        failed_command="pytest tests/test_api.py",
        return_code=1,
        stdout="FAILED tests/test_api.py::test_status",
        stderr="AssertionError: expected 200",
        validator_reasons=["completion_validation_failed"],
        changed_files=["app/api.py"],
        workspace_path=project_dir,
    )

    event = persist_debug_feedback_envelope(
        db=db_session,
        session_id=session.id,
        task_id=task.id,
        session_instance_id=session.instance_id,
        project_dir=project_dir,
        envelope=envelope,
    )
    db_session.commit()

    assert event is not None
    assert event["event_type"] == EventType.DEBUG_FEEDBACK_CAPTURED
    assert event["details"]["task_execution_id"] == execution.id
    assert event["details"]["debug_feedback_captured"] is True
    assert event["details"]["eligible_for_debug_repair"] is True

    row = (
        db_session.query(LogEntry)
        .filter(LogEntry.task_execution_id == execution.id)
        .one()
    )
    metadata = json.loads(row.log_metadata)
    assert metadata["event_type"] == EventType.DEBUG_FEEDBACK_CAPTURED
    assert metadata["debug_feedback_envelope"]["task_execution_id"] == execution.id
    assert metadata["debug_failure_class"] == "pytest_failure"

    journal_events = read_orchestration_events(project_dir, session.id, task.id)
    assert [item["event_type"] for item in journal_events] == [
        EventType.DEBUG_FEEDBACK_CAPTURED,
        EventType.HEALTH_SCORE_UPDATED,
    ]


def test_debug_feedback_is_visible_in_decision_timeline(db_session, tmp_path):
    project_dir, _project, session, task, execution = _seed_execution(
        db_session, tmp_path
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=execution.id,
        task_id=task.id,
        step_index=1,
        failure_phase="completion_verification",
        failed_command="pytest",
        return_code=1,
        stderr="ModuleNotFoundError: No module named 'main'",
        validator_reasons=["Completion verification failed"],
        workspace_path=project_dir,
    )
    persist_debug_feedback_envelope(
        db=db_session,
        session_id=session.id,
        task_id=task.id,
        session_instance_id=session.instance_id,
        project_dir=project_dir,
        envelope=envelope,
    )
    db_session.commit()

    payload = get_session_decision_timeline_payload(db_session, session.id)
    debug_events = [
        event
        for event in payload["events"]
        if event["event_type"] == EventType.DEBUG_FEEDBACK_CAPTURED
    ]

    assert len(debug_events) == 1
    assert debug_events[0]["phase"] == "completion"
    assert debug_events[0]["decision_type"] == "failure"
    assert "module_not_found" in debug_events[0]["summary"]
    assert debug_events[0]["details"]["task_execution_id"] == execution.id


def test_bounded_debug_repair_prompt_requires_json_array(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=2,
        failure_phase="execution",
        failed_command="pytest tests/test_api.py",
        stderr="ModuleNotFoundError: No module named 'main'",
        validator_reasons=["completion_validation_failed"],
        workspace_path=tmp_path,
    )

    prompt = build_bounded_debug_repair_prompt(envelope)

    assert "bare JSON array" in prompt
    assert "one minimal debug repair step" in prompt
    assert "Do not return prose" in prompt
    assert "No module named" in prompt
    assert "Commands execute from the workspace root" in prompt
    assert (
        "Do not cd into the workspace root or any path containing vault/projects"
        in prompt
    )
    assert "full session history" not in prompt.lower()
    assert "task_execution_id" not in prompt


def test_phase11b_debug_prompt_names_cli_source_target_for_uppercase_failure(
    tmp_path,
):
    source_dir = tmp_path / "src" / "small_cli"
    source_dir.mkdir(parents=True)
    (source_dir / "__init__.py").write_text("", encoding="utf-8")
    (source_dir / "cli.py").write_text(
        "import argparse\n"
        "\n"
        "def build_parser():\n"
        "    parser = argparse.ArgumentParser(description='Print a message.')\n"
        "    parser.add_argument('message')\n"
        "    return parser\n"
        "\n"
        "def main(argv=None):\n"
        "    args = build_parser().parse_args(argv)\n"
        "    print(args.message)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_cli.py").write_text(
        "from small_cli.cli import build_parser, main\n"
        "\n"
        "def test_uppercase_option_prints_uppercase_message(capsys):\n"
        "    assert main(['--uppercase', 'hello']) == 0\n"
        "    assert capsys.readouterr().out.strip() == 'HELLO'\n",
        encoding="utf-8",
    )
    failure = (
        "FAILED tests/test_cli.py::test_uppercase_option_prints_uppercase_message\n"
        'assert main(["--uppercase", "hello"]) == 0\n'
        "src/small_cli/cli.py:20: in main\n"
        "args = parser.parse_args(argv)\n"
        "SystemExit: 2\n"
        "usage: __main__.py [-h] message\n"
        "__main__.py: error: unrecognized arguments: --uppercase\n"
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=2,
        failure_phase="execution",
        failed_command="python -m pytest -q",
        stdout=failure,
        workspace_path=tmp_path,
    )
    capsule = collect_workspace_evidence(
        envelope.failure_class,
        tmp_path,
        failure_context=failure,
    )

    prompt = build_bounded_debug_repair_prompt(envelope, capsule)

    assert "Debug source contract:" in prompt
    assert "Existing tests are the failing contract." in prompt
    assert "Do not edit tests or verifier commands." in prompt
    assert "Repair source code under the required target." in prompt
    assert "src/small_cli/cli.py" in prompt
    assert "Required argparse wiring:" in prompt
    assert (
        'In build_parser, add parser.add_argument("--uppercase", action="store_true", ...).'
        in prompt
    )
    assert "In main(argv), read args.uppercase after parse_args(argv)." in prompt
    assert 'Preserve default behavior: format_message("hello") == "hello".' in prompt
    assert "Uppercase only when the --uppercase flag is set." in prompt
    assert (
        "Do not inspect raw sys.argv for --uppercase; use parse_args(argv) and args.uppercase."
        in prompt
    )
    assert (
        "Do not satisfy this by changing tests or making all output uppercase."
        in prompt
    )
    assert 'main(["--uppercase", "hello"]) exits 0 and prints HELLO.' in prompt
    assert "No placeholder/pass/TODO/export-only fixes." in prompt
    assert prompt.index('main(["--uppercase", "hello"]) exits 0 and prints HELLO.') < (
        prompt.index('Preserve default behavior: format_message("hello") == "hello".')
    )


def test_phase11b_debug_prompt_names_import_repair_target_and_symbol(tmp_path):
    source_dir = tmp_path / "src" / "import_repair"
    source_dir.mkdir(parents=True)
    (source_dir / "__init__.py").write_text(
        "from import_repair.formatters import normalize_greeting\n",
        encoding="utf-8",
    )
    (source_dir / "formatters.py").write_text("# TODO\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_formatter.py").write_text(
        "from import_repair import normalize_greeting\n"
        "\n"
        "def test_normalize_greeting_trims_and_title_cases_name():\n"
        "    assert normalize_greeting('  ada   lovelace ') == 'Hello, Ada Lovelace!'\n",
        encoding="utf-8",
    )
    failure = (
        "ImportError while importing test module 'tests/test_formatter.py'.\n"
        "from import_repair import normalize_greeting\n"
        "src/import_repair/__init__.py:3: in <module>\n"
        "from import_repair.formatters import normalize_greeting\n"
        "ImportError: cannot import name 'normalize_greeting' from "
        f"'import_repair.formatters' ({source_dir / 'formatters.py'})\n"
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=2,
        failure_phase="execution",
        failed_command="python -m pytest -q",
        stderr=failure,
        workspace_path=tmp_path,
    )
    capsule = collect_workspace_evidence(
        envelope.failure_class,
        tmp_path,
        failure_context=failure,
    )

    prompt = build_bounded_debug_repair_prompt(envelope, capsule)

    assert "Debug source contract:" in prompt
    assert "src/import_repair/formatters.py" in prompt
    assert "normalize_greeting" in prompt
    assert "Define normalize_greeting in the target module." in prompt
    assert "Hello, Ada Lovelace!" in prompt
    assert "Do not edit tests or verifier commands." in prompt
    assert "No placeholder/pass/TODO/export-only fixes." in prompt


def test_import_error_evidence_infers_missing_submodule_target(tmp_path):
    package_dir = tmp_path / "src" / "math_tools"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("__all__ = ['calculator']\n")
    (package_dir / "calculator.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_operations_import.py").write_text(
        "from math_tools.operations import add\n",
        encoding="utf-8",
    )
    failure_context = (
        "Step verification command failed (`python -c 'import sys; "
        "from math_tools import operations'`):\n"
        "ImportError: cannot import name 'operations' from 'math_tools' "
        f"({package_dir / '__init__.py'})"
    )

    assert (
        infer_missing_python_module_target(failure_context, tmp_path)
        == "src/math_tools/operations.py"
    )

    capsule = collect_workspace_evidence(
        "import_error",
        tmp_path,
        failure_context=failure_context,
    )

    assert "src/math_tools/operations.py" in "\n".join(capsule.results.values())
    assert any("from math_tools" in command for command in capsule.commands_run)
    assert not any("from sys" in command for command in capsule.commands_run)


def test_import_error_evidence_does_not_invent_symbol_file_under_module(tmp_path):
    package_dir = tmp_path / "src" / "small_cli"
    package_dir.mkdir(parents=True)
    source_path = package_dir / "cli.py"
    source_path.write_text(
        "def main(argv=None):\n    return 0\n",
        encoding="utf-8",
    )
    failure_context = (
        "ImportError: cannot import name 'build_parser' from "
        f"'small_cli.cli' ({source_path})"
    )

    assert infer_missing_python_module_target(failure_context, tmp_path) is None

    capsule = collect_workspace_evidence(
        "import_error",
        tmp_path,
        failure_context=failure_context,
    )

    rendered = "\n".join(capsule.results.values())
    assert "src/small_cli/cli/build_parser.py" not in rendered
    assert "./src/small_cli/cli/build_parser.py" not in capsule.files_inspected
    assert "./src/small_cli/cli.py" in capsule.files_inspected


def test_diff_capsule_skips_changed_init_when_missing_submodule_target_is_elsewhere(
    tmp_path,
):
    package_dir = tmp_path / "src" / "math_tools"
    package_dir.mkdir(parents=True)
    init_path = package_dir / "__init__.py"
    init_path.write_text("__all__ = ['calculator', 'operations']\n", encoding="utf-8")
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=2,
        failure_phase="execution",
        failed_command='python -c "from math_tools import operations"',
        stderr=(
            "ImportError: cannot import name 'operations' from 'math_tools' "
            f"({init_path})"
        ),
        changed_files=["src/math_tools/__init__.py"],
        workspace_path=tmp_path,
    )

    capsule = build_diff_capsule(
        pre_checksum={"src/math_tools/__init__.py": "__all__ = ['calculator']\n"},
        project_dir=tmp_path,
        changed_files=["src/math_tools/__init__.py"],
        envelope=envelope,
    )

    assert capsule is None


def test_bounded_debug_repair_payload_requires_single_json_array():
    parsed = [
        {
            "title": "Fix missing import",
            "command": "python3 -c \"print('fixed')\"",
            "verification_command": "python3 -c \"print('ok')\"",
        }
    ]

    normalized = normalize_bounded_debug_repair_payload(parsed)

    assert normalized == {
        "fix_type": "command_fix",
        "fix": "python3 -c \"print('fixed')\"",
        "analysis": "Fix missing import",
        "confidence": "MEDIUM",
        "verification": "python3 -c \"print('ok')\"",
        "expected_files": [],
    }
    assert normalize_bounded_debug_repair_payload({"command": "echo bad"}) is None
    assert normalize_bounded_debug_repair_payload([{"command": "echo bad"}]) is None


def test_zero_test_collect_only_rejects_empty_test_file_command(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=821,
        task_id=863,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stdout="pytest 9.0.3 collected 0 items; package import successful",
        stderr="collected 0 items\nno tests collected in 0.01s",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Create test file",
                "command": "touch tests/test_strtools.py",
                "verification_command": (".venv/bin/python3 -m pytest --collect-only"),
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "zero_test_repair_missing_semantic_test"


def test_zero_test_collect_only_accepts_real_test_file_command(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=821,
        task_id=863,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stdout="pytest 9.0.3 collected 0 items; package import successful",
        stderr="collected 0 items\nno tests collected in 0.01s",
        workspace_path=tmp_path,
    )
    command = (
        "printf 'import strtools\\n\\ndef test_version():\\n"
        '    assert strtools.__version__ == "0.1.0"\\n\' '
        "> tests/test_strtools.py"
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Create minimal strtools smoke test",
                "command": command,
                "verification_command": (".venv/bin/python3 -m pytest --collect-only"),
                "expected_files": ["tests/test_strtools.py"],
            }
        ],
        envelope=envelope,
    )

    assert result.rejection_reason is None
    assert result.payload["fix_type"] == "command_fix"
    assert result.payload["fix"] == command
    assert result.payload["expected_files"] == ["tests/test_strtools.py"]


def test_zero_test_collect_only_derives_expected_file_for_real_test_command(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=822,
        task_id=869,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stdout="pytest collected 0 items",
        stderr="no tests collected in 0.01s",
        workspace_path=tmp_path,
    )
    command = (
        "echo 'import strtools\\ndef test_version():\\n"
        '    assert strtools.__version__ == "0.1.0"\' '
        "> tests/test_strtools.py"
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Create minimal test file",
                "command": command,
                "verification_command": (
                    ".venv/bin/python3 -m pytest tests/test_strtools.py -v"
                ),
            }
        ],
        envelope=envelope,
    )

    assert result.rejection_reason is None
    assert result.payload["expected_files"] == ["tests/test_strtools.py"]


def test_zero_test_collect_only_rejects_ambiguous_test_paths(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=822,
        task_id=869,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stderr="collected 0 items",
        workspace_path=tmp_path,
    )
    command = (
        "echo 'import strtools\\ndef test_version():\\n"
        "    assert strtools.__version__' > tests/test_strtools.py; "
        "cp tests/test_strtools.py tests/test_version.py"
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Create multiple test files",
                "command": command,
                "verification_command": ".venv/bin/python3 -m pytest --collect-only",
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "zero_test_repair_missing_semantic_test"


def test_zero_test_collect_only_rejects_non_test_write_path(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=822,
        task_id=869,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stderr="collected 0 items",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Write a non-test file",
                "command": (
                    "echo 'import strtools\\ndef test_version():\\n"
                    "    assert strtools.__version__' > tests/strtools_check.py"
                ),
                "verification_command": ".venv/bin/python3 -m pytest --collect-only",
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "zero_test_repair_missing_semantic_test"


def test_zero_test_collect_only_rejects_test_without_function(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=822,
        task_id=869,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stderr="collected 0 items",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Write import-only test module",
                "command": (
                    "echo 'import strtools\\nassert strtools.__version__' "
                    "> tests/test_strtools.py"
                ),
                "verification_command": ".venv/bin/python3 -m pytest --collect-only",
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "zero_test_repair_missing_semantic_test"


def test_zero_test_collect_only_rejects_test_without_assertion_or_import(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=822,
        task_id=869,
        step_index=3,
        failure_phase="execution",
        failed_command=".venv/bin/python3 -m pytest --collect-only",
        stderr="collected 0 items",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Write empty test function",
                "command": (
                    "echo 'def test_version():\\n    pass' " "> tests/test_strtools.py"
                ),
                "verification_command": ".venv/bin/python3 -m pytest --collect-only",
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "zero_test_repair_missing_semantic_test"


def test_non_zero_test_debug_repair_command_is_unaffected(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=900,
        task_id=901,
        step_index=2,
        failure_phase="execution",
        failed_command="python3 -m pytest -q",
        stderr="1 failed, 4 passed",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Create marker file",
                "command": "touch tests/test_marker.py",
                "verification_command": "python3 -m pytest -q",
            }
        ],
        envelope=envelope,
    )

    assert result.rejection_reason is None
    assert result.payload["fix"] == "touch tests/test_marker.py"


def test_diff_scoped_compliance_retry_accepts_command_list_shape():
    result = normalize_diff_scoped_compliance_retry_command_list(
        json.dumps(
            [
                {
                    "title": "Run focused verifier",
                    "command": "python3 -m pytest -q",
                    "verification_command": "python3 -m pytest -q",
                }
            ]
        ),
        source_edit_context=True,
    )

    assert result.rejection_reason is None
    assert result.payload["fix_type"] == "command_fix"
    assert result.payload["fix"] == "python3 -m pytest -q"
    assert result.payload["verification"] == "python3 -m pytest -q"


def test_diff_scoped_compliance_retry_list_fallback_handles_json_looking_output():
    raw_output = """
[
  {
    "title": "Run focused verifier",
    "command": "python3 -m pytest -q -k "ok"",
    "verification_command": "python3 -m pytest -q -k "ok""
  }
]
"""

    result = normalize_diff_scoped_compliance_retry_command_list(
        raw_output,
        source_edit_context=True,
    )

    assert result.rejection_reason is None
    assert result.payload["fix_type"] == "command_fix"
    assert result.payload["fix"] == 'python3 -m pytest -q -k "ok"'
    assert result.payload["verification"] == 'python3 -m pytest -q -k "ok"'


def test_diff_scoped_compliance_retry_list_fallback_handles_fenced_output():
    raw_output = """
```json
[
  {
    "title": "Run focused verifier",
    "command": "python3 -m pytest -q -k "ok"",
    "verification_command": "python3 -m pytest -q -k "ok""
  }
]
```
"""

    result = normalize_diff_scoped_compliance_retry_command_list(
        raw_output,
        source_edit_context=True,
    )

    assert result.rejection_reason is None
    assert result.payload["fix_type"] == "command_fix"
    assert result.payload["fix"] == 'python3 -m pytest -q -k "ok"'
    assert result.payload["verification"] == 'python3 -m pytest -q -k "ok"'


def test_bounded_debug_repair_normalizer_keeps_multi_command_list_shape_rejected():
    parsed = [
        {
            "title": "Run first verifier",
            "command": "python3 -m pytest -q",
            "verification_command": "python3 -m pytest -q",
        },
        {
            "title": "Run second verifier",
            "command": "python3 -m pytest -q",
            "verification_command": "python3 -m pytest -q",
        },
    ]

    result = normalize_bounded_debug_repair_payload_detailed(parsed)

    assert result.payload is None
    assert result.rejection_reason == "unsupported_shape"


def test_bounded_debug_repair_observability_classifies_rejected_live_boundary():
    parsed = [
        {
            "title": "Run first verifier",
            "command": "python3 -m pytest -q",
            "verification_command": "python3 -m pytest -q",
        },
        {
            "title": "Run second verifier",
            "command": "python3 -m pytest -q",
            "verification_command": "python3 -m pytest -q",
        },
    ]

    evidence = build_bounded_debug_repair_observability(
        request_id="debug-repair-test-1",
        provider_response={
            "backend": "openai_chat_completions",
            "output": json.dumps(parsed),
            "provider_response_observability": {
                "raw_response_type": "dict",
                "raw_response_length": 321,
                "raw_top_level_json_type": "dict",
                "raw_top_level_keys": ["choices", "id"],
                "raw_nested_candidate_keys": {
                    "choices[0]": ["message"],
                    "choices[0].message": ["content"],
                },
                "content_type": "str",
                "normalization_branch": "choices_message_content_string",
            },
        },
        normalized_response=json.dumps(parsed),
        parsed_data=parsed,
        parser_branch="json.loads",
        rejection_reason="unsupported_shape",
        exception_type="ValueError",
        workspace_mutated=False,
    )

    assert evidence["request_id"] == "debug-repair-test-1"
    assert evidence["provider_classification"] == "openai_chat_completions"
    assert evidence["raw_response_type"] == "dict"
    assert evidence["raw_response_length"] == 321
    assert evidence["top_level_json_type"] == "list"
    assert evidence["top_level_keys"] == []
    assert evidence["nested_candidate_keys"] == [
        "command",
        "title",
        "verification_command",
    ]
    assert evidence["shape_classification"] == "multi_repair_item_list"
    assert evidence["supported_shapes"]
    assert evidence["rejection_code"] == "unsupported_shape"
    assert evidence["exception_type"] == "ValueError"
    assert evidence["candidate_operations_extracted"] == 0
    assert evidence["workspace_mutation_occurred"] is False


def test_diff_scoped_compliance_retry_requires_command_and_verification():
    missing_command = normalize_diff_scoped_compliance_retry_command_list(
        json.dumps(
            [
                {
                    "title": "Missing command",
                    "verification_command": "python3 -m pytest -q",
                }
            ]
        )
    )
    missing_verification = normalize_diff_scoped_compliance_retry_command_list(
        json.dumps(
            [
                {
                    "title": "Missing verifier",
                    "command": "python3 -m pytest -q",
                }
            ]
        )
    )

    assert missing_command.payload is None
    assert missing_command.rejection_reason == "missing_command"
    assert missing_verification.payload is None
    assert missing_verification.rejection_reason == "missing_verification_command"


def test_diff_scoped_compliance_retry_preserves_source_context_command_safety(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="execution",
        failed_command="python3 -m pytest -q",
        stderr="SyntaxError: unterminated triple-quoted string literal",
        changed_files=["src/medium_cli/cli.py"],
        workspace_path=tmp_path,
    )

    result = normalize_diff_scoped_compliance_retry_command_list(
        json.dumps(
            [
                {
                    "title": "Patch source with shell",
                    "command": "sed -i 's/bad/good/' src/medium_cli/cli.py",
                    "verification_command": "python3 -m py_compile src/medium_cli/cli.py",
                }
            ]
        ),
        envelope=envelope,
        source_edit_context=True,
    )

    assert result.payload is None
    assert result.rejection_reason == "source_context_command_fix_rejected"


def test_phase7f_valid_bounded_repair_is_retried_and_succeeds(db_session, tmp_path):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_import - AssertionError",
                "error": "AssertionError: missing import",
                "returncode": 1,
            },
            {
                "output": json.dumps(
                    [
                        {
                            "title": "Fix test command",
                            "diagnosis": "Scripted diagnosis.",
                            "command": "python3 -m py_compile tests/test_demo.py",
                            "verification_command": "python3 -m py_compile tests/test_demo.py",
                        }
                    ]
                )
            },
            {
                "status": "success",
                "output": "fixed",
                "files_changed": [],
            },
        ]
    )
    ctx, execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )
    (ctx.orchestration_state.project_dir / "tests").mkdir(parents=True)
    (ctx.orchestration_state.project_dir / "tests" / "test_demo.py").write_text(
        "def test_import():\n    assert True\n", encoding="utf-8"
    )

    accepted_plan = deepcopy(ctx.orchestration_state.plan)
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert len(runtime.prompts) == 2
    assert "Return a bare JSON array" in runtime.prompts[1]
    assert runtime.kwargs[1]["diagnostic_label"] == "BOUNDED_EXECUTION_DEBUG_REPAIR"
    assert (
        runtime.kwargs[1]["diagnostic_metadata"]["diagnostic_label_architecture"]
        == "BOUNDED_EXECUTION_DEBUG_REPAIR"
    )
    assert runtime.kwargs[1]["diagnostic_metadata"]["debug_prompt_mode"] == (
        "phase7f_bounded_debug_repair"
    )
    assert (
        runtime.kwargs[1]["diagnostic_metadata"]["debug_prompt_mode_architecture"]
        == "bounded_execution_debug_repair"
    )
    assert runtime.kwargs[1]["diagnostic_metadata"]["debug_failure_class"]
    assert runtime.kwargs[1]["diagnostic_metadata"]["task_execution_id"] == execution.id
    assert runtime.kwargs[1]["diagnostic_metadata"]["step_index"] == 1
    assert ctx.orchestration_state.debug_repair_task_execution_ids == [execution.id]
    retried = _retry_time_steps(ctx, 0)
    assert len(retried) == 1
    assert retried[0]["commands"] == ["python3 -m py_compile tests/test_demo.py"]
    assert ctx.orchestration_state.plan == accepted_plan
    assert ctx.orchestration_state.plan[0]["commands"] == ["custom-test-command"]
    # Resume input: the latest checkpoint and Task.steps hold the accepted Plan.
    checkpoint = CheckpointService(db_session).load_checkpoint(
        ctx.session_id, checkpoint_name="autosave_latest"
    )
    assert checkpoint["orchestration_state"]["plan"] == accepted_plan
    assert json.loads(ctx.task.steps) == accepted_plan
    assert ctx.orchestration_state.current_step_index == 1


def _effective_format_summary_signatures(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        [arg.arg for arg in node.args.args]
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "format_summary"
    ]


def _run_signature_guard_wiring_case(db_session, tmp_path, monkeypatch, candidate):
    events = []
    monkeypatch.setattr(
        execution_loop_module,
        "append_orchestration_event",
        lambda **kwargs: events.append(kwargs) or {"event_id": f"event-{len(events)}"},
    )
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_formatting.py",
                "error": "AssertionError",
                "returncode": 1,
                "files_changed": ["src/pkg/formatting.py"],
            },
            {"output": json.dumps([candidate])},
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/pkg/formatting.py"],
        step_overrides={"commands": ["custom-test-command"], "ops": []},
    )
    source = ctx.orchestration_state.project_dir / "src" / "pkg" / "formatting.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "def format_summary(total: int, completed: int) -> str:\n    return f'{total} tasks, {completed} complete'\n",
        encoding="utf-8",
    )
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )
    rejected = [e for e in events if e["event_type"] == EventType.REPAIR_REJECTED]
    return result, rejected, source, ctx


def test_bounded_execution_debug_repair_rejects_signature_change_before_apply(
    db_session, tmp_path, monkeypatch
):
    candidate = {
        "diagnosis": "Scripted diagnosis.",
        "repair_type": "ops_fix",
        "ops": [
            {
                "op": "write_file",
                "path": "src/pkg/formatting.py",
                "content": "def format_summary(store):\n    return str(store)\n",
            }
        ],
        "verification_command": "python3 -m py_compile src/pkg/formatting.py",
    }
    result, rejected, source, ctx = _run_signature_guard_wiring_case(
        db_session, tmp_path, monkeypatch, candidate
    )
    assert (
        result["reason"]
        == "bounded_execution_debug_repair_signature_contract_violation"
    )
    details = rejected[-1]["details"]
    violation = details["bounded_execution_debug_repair_signature_violations"][0]
    assert violation["violation_type"] == "signature_changed"
    assert violation["path"] == "src/pkg/formatting.py"
    assert violation["qualified_name"] == "format_summary"
    assert _effective_format_summary_signatures(source) == [["total", "completed"]]
    assert ctx.orchestration_state.plan[0].get("ops") == []


def test_bounded_execution_debug_repair_rejects_duplicate_signature_before_apply(
    db_session, tmp_path, monkeypatch
):
    content = "def format_summary(total: int, completed: int) -> str:\n    return ''\n\ndef format_summary(store):\n    return str(store)\n"
    candidate = {
        "diagnosis": "Scripted diagnosis.",
        "repair_type": "ops_fix",
        "ops": [
            {"op": "write_file", "path": "src/pkg/formatting.py", "content": content}
        ],
        "verification_command": "python3 -m py_compile src/pkg/formatting.py",
    }
    result, rejected, source, _ctx = _run_signature_guard_wiring_case(
        db_session, tmp_path, monkeypatch, candidate
    )
    assert (
        result["reason"]
        == "bounded_execution_debug_repair_signature_contract_violation"
    )
    violation = rejected[-1]["details"][
        "bounded_execution_debug_repair_signature_violations"
    ][0]
    assert violation["violation_type"] == "duplicate_definition"
    assert violation["qualified_name"] == "format_summary"
    assert _effective_format_summary_signatures(source) == [["total", "completed"]]


def test_weak_verifier_command_fix_is_low_value_marker_repair():
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=(
            'python -c "import sys; '
            "sys.exit(0 if '--uppercase' in sys.argv else 1)\""
        ),
        stderr="Step verification command failed",
        changed_files=["src/small_cli/cli.py"],
        workspace_path=".",
    )
    debug_data = {
        "fix_type": "command_fix",
        "fix": "echo '--uppercase' >> validate_seed.py",
        "verification": (
            'python -c "import sys; '
            "sys.exit(0 if '--uppercase' in sys.argv else 1)\" --uppercase"
        ),
    }

    assert envelope.failure_class == "completion_validation_failed"
    assert _is_low_value_weak_verifier_command_fix(envelope, debug_data)


def test_weak_verifier_repair_preserves_budget_for_later_pytest_failure():
    weak_envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=(
            'python -c "import sys; '
            "sys.exit(0 if '--uppercase' in sys.argv else 1)\""
        ),
        stderr="Step verification command failed",
        changed_files=["src/small_cli/cli.py"],
        workspace_path=".",
    )
    weak_debug_data = {
        "fix_type": "command_fix",
        "fix": "echo '--uppercase' >> validate_seed.py",
        "verification": (
            'python -c "import sys; '
            "sys.exit(0 if '--uppercase' in sys.argv else 1)\" --uppercase"
        ),
    }
    pytest_envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=2,
        failure_phase="execution",
        failed_command="python -m pytest tests/test_cli.py -q",
        stdout="FAILED tests/test_cli.py::test_uppercase - AssertionError",
        changed_files=["src/small_cli/cli.py"],
        workspace_path=".",
    )

    assert _is_weak_completion_verifier_failure(weak_envelope)
    assert _is_low_value_weak_verifier_command_fix(weak_envelope, weak_debug_data)
    assert not _debug_repair_materially_changes_source_or_tests(weak_debug_data)
    assert pytest_envelope.failure_class == "pytest_failure"
    assert pytest_envelope.eligible_for_debug_repair


def test_source_step_validation_not_implemented_is_bounded_debug_eligible(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="test -f src/medium_cli/store.py",
        stdout='raise NotImplementedError("summary counts are not implemented yet")',
        stderr=(
            "Step failed implementation validation: store.py still contains "
            "not-implemented markers"
        ),
        validator_reasons=["store.py still contains not-implemented markers"],
        workspace_path=tmp_path,
    )

    assert envelope.failure_class == "source_step_validation"
    assert envelope.eligible_for_debug_repair


def test_source_step_validation_weak_verification_is_bounded_debug_eligible(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="test -f src/medium_cli/store.py",
        stderr="Step verification is too weak for implementation-heavy work",
        validator_reasons=[
            "Step verification is too weak for implementation-heavy work"
        ],
        workspace_path=tmp_path,
    )

    assert envelope.failure_class == "source_step_validation"
    assert envelope.eligible_for_debug_repair


def test_source_step_validation_prompt_includes_medium_test_contract(tmp_path):
    source_dir = tmp_path / "src" / "medium_cli"
    source_dir.mkdir(parents=True)
    (source_dir / "__init__.py").write_text("", encoding="utf-8")
    (source_dir / "store.py").write_text(
        "from dataclasses import dataclass\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class Task:\n"
        "    title: str\n"
        "    completed: bool = False\n"
        "\n"
        "class TaskStore:\n"
        "    def __init__(self) -> None:\n"
        "        self._tasks = []\n"
        "\n"
        "    def add(self, title: str, *, completed: bool = False) -> Task:\n"
        "        task = Task(title, completed)\n"
        "        self._tasks.append(task)\n"
        "        return task\n"
        "\n"
        "    def summary(self) -> tuple[int, int]:\n"
        "        raise NotImplementedError('summary counts are not implemented yet')\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_summary.py").write_text(
        "from medium_cli.store import TaskStore\n"
        "\n"
        "def test_store_summary_counts_total_and_completed():\n"
        "    store = TaskStore()\n"
        "    store.add('write docs', completed=True)\n"
        "    store.add('ship feature', completed=False)\n"
        "    store.add('close ticket', completed=True)\n"
        "\n"
        "    assert store.summary() == (3, 2)\n",
        encoding="utf-8",
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="test -f src/medium_cli/store.py",
        stdout=(
            "$ cat src/medium_cli/store.py\n"
            "raise NotImplementedError('summary counts are not implemented yet')"
        ),
        stderr=(
            "Step failed implementation validation: store.py still contains "
            "not-implemented markers | Step verification is too weak for "
            "implementation-heavy work"
        ),
        validator_reasons=[
            "store.py still contains not-implemented markers",
            "Step verification is too weak for implementation-heavy work",
        ],
        workspace_path=tmp_path,
    )

    prompt = build_bounded_debug_repair_prompt(envelope)

    assert envelope.failure_class == "source_step_validation"
    assert "Debug source contract:" in prompt
    assert "Existing tests are the failing contract." in prompt
    assert "src/medium_cli/store.py" in prompt
    assert "store.summary() should equal (3, 2)" in prompt
    assert "Do not edit tests or verifier commands." in prompt
    assert "Source-context structured repair contract:" in prompt
    assert "ops_fix" in prompt
    assert "write_file, append_file, or replace_in_file" in prompt
    assert (
        "write_file and append_file operations must include content, not new" in prompt
    )
    assert (
        "write_file/append_file use content; replace_in_file uses old and new" in prompt
    )
    assert "prefer write_file with complete grounded file content" in prompt
    assert "exact current old text is not visible" in prompt
    assert (
        "replace_in_file only when old is copied exactly from a visible current source excerpt"
        in prompt
    )
    assert "Never infer replace_in_file.old signatures from tests" in prompt
    assert "Preserve imports and existing public function/class signatures" in prompt
    assert "Do not use command_fix for source file changes" in prompt
    assert "command_fix is only for verifier/command-only repairs" in prompt
    assert (
        "Do not use shell commands, heredocs, cat > file, sed, or python -c" in prompt
    )
    assert (
        '{"diagnosis":"...","repair_type":"ops_fix","ops":[{"op":"write_file"' in prompt
    )
    assert '"content":"complete file content"' in prompt
    assert (
        "step object must include title, command, and verification_command"
        not in prompt
    )
    assert "command-driven" not in prompt


def test_source_step_validation_prompt_includes_changed_file_source_excerpts(tmp_path):
    source_dir = tmp_path / "src" / "medium_cli"
    source_dir.mkdir(parents=True)
    (source_dir / "__init__.py").write_text("", encoding="utf-8")
    (source_dir / "store.py").write_text(
        "from dataclasses import dataclass\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class Task:\n"
        "    title: str\n"
        "    completed: bool = False\n"
        "\n"
        "class TaskStore:\n"
        "    def summary(self) -> tuple[int, int]:\n"
        "        raise NotImplementedError('summary counts are not implemented yet')\n",
        encoding="utf-8",
    )
    (source_dir / "formatting.py").write_text(
        "def format_summary(total: int, completed: int) -> str:\n"
        "    raise NotImplementedError('summary formatting is not implemented yet')\n",
        encoding="utf-8",
    )
    (source_dir / "cli.py").write_text(
        "from medium_cli.store import TaskStore\n"
        "from medium_cli.formatting import format_summary\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_summary.py").write_text(
        "from medium_cli.store import TaskStore\n"
        "\n"
        "def test_store_summary_counts_total_and_completed():\n"
        "    assert TaskStore().summary() == (3, 2)\n",
        encoding="utf-8",
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="python3 -m pytest -q",
        stderr="Step failed implementation validation",
        validator_reasons=[
            "formatting.py still contains not-implemented markers",
            "store.py still contains not-implemented markers",
        ],
        changed_files=[
            "src/medium_cli/formatting.py",
            "src/medium_cli/store.py",
            "src/medium_cli/cli.py",
        ],
        workspace_path=tmp_path,
    )

    prompt = build_bounded_debug_repair_prompt(envelope)

    assert "Current source excerpts from changed_files:" in prompt
    assert "higher priority than inferring source shape from tests alone" in prompt
    assert "--- src/medium_cli/formatting.py" in prompt
    assert "--- src/medium_cli/store.py" in prompt
    assert "--- src/medium_cli/cli.py" in prompt
    assert "class TaskStore:" in prompt
    assert "from medium_cli.store import TaskStore" in prompt
    assert prompt.index("Current source excerpts from changed_files:") < prompt.index(
        "Debug source contract:"
    )


def test_source_step_validation_source_excerpts_are_bounded(tmp_path):
    source_dir = tmp_path / "src" / "medium_cli"
    source_dir.mkdir(parents=True)
    long_source = "class TaskStore:\n" + "\n".join(
        f"    def method_{index}(self): return {index}" for index in range(200)
    )
    (source_dir / "store.py").write_text(long_source, encoding="utf-8")
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="python3 -m pytest -q",
        stderr="Step failed implementation validation",
        validator_reasons=["store.py still contains not-implemented markers"],
        changed_files=["src/medium_cli/store.py"],
        workspace_path=tmp_path,
    )

    prompt = build_bounded_debug_repair_prompt(envelope)
    section = prompt.split("Current source excerpts from changed_files:", 1)[1].split(
        "Source-context structured repair contract:",
        1,
    )[0]

    assert "--- src/medium_cli/store.py" in section
    assert "truncated" in section
    assert "method_199" not in section
    assert len(section) < 1600


def test_phase7f_non_source_prompt_does_not_force_ops_fix(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="execution",
        failed_command="python3 -m pytest -q",
        stderr="pytest command failed because --maxfail was missing",
        validator_reasons=["completion_validation_failed"],
        workspace_path=tmp_path,
    )

    prompt = build_bounded_debug_repair_prompt(envelope)

    assert "Source-context structured repair contract:" not in prompt
    assert "Current source excerpts from changed_files:" not in prompt
    assert "command_fix is only for verifier/command-only repairs" not in prompt
    assert "prefer write_file with complete grounded file content" not in prompt
    assert "Never infer replace_in_file.old signatures from tests" not in prompt
    assert "command_fix step object" in prompt
    assert (
        "step object must include diagnosis, title, command, and verification_command"
        in prompt
    )
    assert "command-driven" in prompt


def test_source_context_command_fix_rejected_remains_enforced(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="step_validation",
        failed_command="ls src/medium_cli tests",
        stderr="store.py still contains not-implemented markers",
        validator_reasons=["store.py still contains not-implemented markers"],
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "title": "Rewrite source with shell",
                "command": "cat > src/medium_cli/store.py << 'EOF'\npass\nEOF",
                "verification_command": "python3 -m pytest -q",
            }
        ],
        envelope=envelope,
        source_edit_context=True,
    )

    assert result.payload is None
    assert result.rejection_reason == "source_context_command_fix_rejected"


def test_ops_fix_write_file_new_field_reports_invalid_ops_not_missing_command(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="execution",
        failed_command="python3 -m pytest -q",
        stderr="ModuleNotFoundError: No module named 'import_repair.formatters'",
        workspace_path=tmp_path,
    )

    result = normalize_bounded_debug_repair_payload_detailed(
        [
            {
                "repair_type": "ops_fix",
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/import_repair/formatters.py",
                        "new": "def normalize_greeting(name):\n    return name\n",
                    }
                ],
                "verification_command": "python3 -m pytest -q",
            }
        ],
        envelope=envelope,
    )

    assert result.payload is None
    assert result.rejection_reason == "invalid_ops_fix_ops"
    assert result.parsed_shape == {
        "type": "list",
        "length": 1,
        "first_item_type": "dict",
        "first_item_keys": ["ops", "repair_type", "verification_command"],
    }


def test_unrelated_unknown_failure_stays_legacy_ineligible(tmp_path):
    envelope = build_debug_feedback_envelope(
        task_execution_id=123,
        task_id=45,
        step_index=1,
        failure_phase="execution",
        failed_command="cat README.md",
        stderr="Unexpected empty output",
        validator_reasons=["read-only inspection did not produce useful output"],
        workspace_path=tmp_path,
    )

    assert envelope.failure_class == "unknown"
    assert not envelope.eligible_for_debug_repair


def test_command_fix_replaces_failed_structured_ops_before_retry(db_session, tmp_path):
    runtime = _FakeRuntime(
        [
            {
                "output": json.dumps(
                    {
                        "fix_type": "command_fix",
                        "analysis": "Run a direct JSON update instead of retrying the stale replace op.",
                        "fix": "node -e \"console.log('patched')\"",
                        "confidence": "HIGH",
                    }
                )
            },
            {
                "status": "success",
                "output": "patched",
                "files_changed": ["package.json"],
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Update package.json",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "package.json",
                    "old": '"version": "1.0.0"',
                    "new": '"version": "1.1.0"',
                }
            ],
            "commands": [],
            "expected_files": ["package.json"],
        },
    )
    (ctx.orchestration_state.project_dir / "package.json").write_text(
        '{"name":"demo","version":"1.1.0"}\n',
        encoding="utf-8",
    )

    accepted_plan = deepcopy(ctx.orchestration_state.plan)
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed"
    retried = _retry_time_steps(ctx, 0)
    assert len(retried) == 1
    repaired_step = retried[0]
    assert repaired_step["commands"] == ["node -e \"console.log('patched')\""]
    assert repaired_step.get("ops") == []
    assert ctx.orchestration_state.plan == accepted_plan


def test_code_fix_verification_replaces_stale_commands_before_retry(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "status": "success",
                "output": "index present",
            },
            {
                "output": json.dumps(
                    {
                        "fix_type": "code_fix",
                        "analysis": "Use the existing nested stylesheet path.",
                        "fix": "Verify css/style.css instead of style.css.",
                        "verification": "ls css",
                        "expected_files": ["index.html", "css/style.css"],
                        "confidence": "HIGH",
                    }
                )
            },
            {
                "status": "success",
                "output": "verified",
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Inspect existing page",
            "commands": ["cat index.html", "cat style.css"],
            "verification": "",
            "expected_files": ["index.html", "style.css"],
        },
    )
    (ctx.orchestration_state.project_dir / "index.html").write_text(
        "<link rel='stylesheet' href='css/style.css'>",
        encoding="utf-8",
    )
    (ctx.orchestration_state.project_dir / "css").mkdir()
    (ctx.orchestration_state.project_dir / "css" / "style.css").write_text(
        "body { color: green; }",
        encoding="utf-8",
    )

    accepted_plan = deepcopy(ctx.orchestration_state.plan)
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed"
    retried = _retry_time_steps(ctx, 0)
    # The first retry reran the unchanged step; the last one ran the fix.
    assert len(retried) == 2
    assert retried[0]["commands"] == ["cat index.html", "cat style.css"]
    repaired_step = retried[-1]
    assert repaired_step["commands"] == ["ls css"]
    assert repaired_step["verification"] == "ls css"
    assert repaired_step["expected_files"] == ["index.html", "css/style.css"]
    assert ctx.orchestration_state.plan == accepted_plan


def test_non_actionable_code_fix_for_structured_ops_is_rejected(db_session, tmp_path):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_value",
                "error": "AssertionError: value missing",
                "returncode": 1,
            },
            {
                "output": json.dumps(
                    {
                        "fix_type": "code_fix",
                        "analysis": "The JSON needs a scripts field.",
                        "fix": "Edit package.json to add scripts.test.",
                        "confidence": "MEDIUM",
                    }
                )
            },
            {
                "status": "success",
                "output": "this retry should not run",
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Update package.json",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "package.json",
                    "old": '"version": "1.0.0"',
                    "new": '"version": "1.1.0"',
                }
            ],
            "commands": [],
            "expected_files": ["package.json"],
        },
    )
    (ctx.orchestration_state.project_dir / "package.json").write_text(
        '{"name":"demo","version":"1.1.0"}\n',
        encoding="utf-8",
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result == {
        "status": "failed",
        "reason": "non_actionable_code_fix_for_structured_ops",
    }
    assert len(runtime.prompts) == 1
    assert ctx.task.status == TaskStatus.FAILED
    assert "not actionable" in ctx.task.error_message


def test_max_step_attempts_pauses_session(db_session, tmp_path, monkeypatch):
    import app.services.orchestration.phases.execution_loop as execution_loop

    monkeypatch.setattr(execution_loop, "MAX_STEP_ATTEMPTS", 1)
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "still failing",
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Run impossible command",
            "commands": ["false"],
            "verification": "",
        },
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result == {"status": "failed", "reason": "max_attempts_reached"}
    db_session.refresh(ctx.session)
    assert ctx.session.status == "paused"
    assert ctx.session.is_active is False
    assert ctx.session.last_alert_level == "error"


def test_typed_ops_fix_replaces_failed_structured_ops_before_retry(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "output": json.dumps(
                    {
                        "fix_type": "replace_op",
                        "analysis": "Rewrite package.json because exact replacement is stale.",
                        "replacement_ops": [
                            {
                                "op": "write_file",
                                "path": "package.json",
                                "content": '{"name":"demo","version":"1.1.0","scripts":{"test":"echo test ok"}}\n',
                            }
                        ],
                        "verification": "node -e \"const p=require('./package.json'); if(p.version !== '1.1.0') process.exit(1)\"",
                        "expected_files": ["package.json"],
                    }
                )
            },
            {
                "status": "success",
                "output": "write_file package.json",
                "files_changed": ["package.json"],
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Update package.json",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "package.json",
                    "old": '"version": "1.0.0"',
                    "new": '"version": "1.1.0"',
                }
            ],
            "commands": [],
            "expected_files": ["package.json"],
        },
    )
    (ctx.orchestration_state.project_dir / "package.json").write_text(
        '{"name":"demo","version":"1.1.0"}\n',
        encoding="utf-8",
    )

    accepted_plan = deepcopy(ctx.orchestration_state.plan)
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed"
    retried = _retry_time_steps(ctx, 0)
    assert len(retried) == 1
    repaired_step = retried[0]
    assert repaired_step["commands"] == []
    assert repaired_step["ops"] == [
        {
            "op": "write_file",
            "path": "package.json",
            "content": '{"name":"demo","version":"1.1.0","scripts":{"test":"echo test ok"}}\n',
        }
    ]
    assert (ctx.orchestration_state.project_dir / "package.json").read_text(
        encoding="utf-8"
    ) == '{"name":"demo","version":"1.1.0","scripts":{"test":"echo test ok"}}\n'
    assert ctx.orchestration_state.plan == accepted_plan


def test_wrapped_typed_ops_fix_applies_to_repeated_structured_op_failures(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "output": json.dumps(
                    {
                        "fix_type": "replace_op",
                        "analysis": "Rewrite package.json because exact replacement is stale.",
                        "replacement_ops": [
                            {
                                "op": "write_file",
                                "path": "package.json",
                                "content": '{"name":"demo","version":"1.1.0","scripts":{"test":"echo test ok"}}\n',
                            }
                        ],
                        "expected_files": ["package.json"],
                    }
                )
            },
            {
                "output": json.dumps(
                    {
                        "projectContextChars": 15365,
                        "nonProjectContextChars": 33281,
                        "finalAssistantVisibleText": (
                            "```json\n"
                            "{\n"
                            '  "fix_type": "replace_op",\n'
                            '  "analysis": "Rewrite README.md because exact replacement is stale.",\n'
                            '  "replacement_ops": [\n'
                            '    {"op": "write_file", "path": "README.md", "content": "# Demo\\n\\nPackage metadata fixture.\\n\\n## Changelog\\n- 1.1.0\\n"}\n'
                            "  ],\n"
                            '  "confidence": "HIGH"\n'
                            "}\n```"
                        ),
                    }
                )
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={
            "description": "Update package.json",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "package.json",
                    "old": '"version": "1.0.0"',
                    "new": '"version": "1.1.0"',
                }
            ],
            "commands": [],
            "expected_files": ["package.json"],
        },
    )
    ctx.orchestration_state.plan.append(
        {
            "step_number": 2,
            "description": "Update README.md version",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "README.md",
                    "old": "Version: 1.0.0",
                    "new": "Version: 1.1.0",
                }
            ],
            "commands": [],
            "verification": "",
            "rollback": None,
            "expected_files": ["README.md"],
        }
    )
    ctx.orchestration_state.reasoning_artifact["planned_actions"] = [
        "Update package.json",
        "Update README.md version",
    ]
    checkpoint = (
        db_session.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == ctx.task_id,
            TaskCheckpoint.session_id == ctx.session_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .one()
    )
    authority = executor_test_authority(
        ctx.orchestration_state.project_dir,
        [],
        plan=ctx.orchestration_state.plan,
        existing_paths=["package.json", "README.md"],
    )
    checkpoint.state_snapshot = json.dumps(
        {
            "stage": "plan",
            "status": "accepted",
            "details": {"accepted_path_authority": authority.to_dict()},
        }
    )
    db_session.flush()
    (ctx.orchestration_state.project_dir / "package.json").write_text(
        '{"name":"demo","version":"1.1.0"}\n',
        encoding="utf-8",
    )
    (ctx.orchestration_state.project_dir / "README.md").write_text(
        "# Demo\n\nPackage metadata fixture.\n",
        encoding="utf-8",
    )

    accepted_plan = deepcopy(ctx.orchestration_state.plan)
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert len(runtime.prompts) == 2
    retried_first = _retry_time_steps(ctx, 0)
    assert len(retried_first) == 1
    assert retried_first[0]["ops"][0]["op"] == "write_file"
    retried_second = _retry_time_steps(ctx, 1)
    assert len(retried_second) == 1
    assert retried_second[0]["ops"] == [
        {
            "op": "write_file",
            "path": "README.md",
            "content": (
                "# Demo\n\nPackage metadata fixture.\n\n## Changelog\n- 1.1.0\n"
            ),
        }
    ]
    assert ctx.orchestration_state.plan == accepted_plan
    assert "1.1.0" in (ctx.orchestration_state.project_dir / "README.md").read_text(
        encoding="utf-8"
    )


def test_phase7f_ops_fix_stale_replace_correction_prevents_partial_mutation(
    db_session, tmp_path, monkeypatch
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_value",
                "error": "AssertionError: value missing",
                "returncode": 1,
            },
        ]
    )
    debug_runtime = _FakeDebugRepairRuntime(
        [
            {
                "output": json.dumps(
                    [
                        {
                            "diagnosis": "Scripted diagnosis.",
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": "def implemented() -> bool:\n    return False\n",
                                    "new": "def implemented() -> bool:\n    return True\n",
                                },
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": 'def value(store: Store) -> int:\n    raise NotImplementedError("value missing")\n',
                                    "new": "def value() -> int:\n    return 1\n",
                                },
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
            {
                "output": json.dumps(
                    [
                        {
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": "def implemented() -> bool:\n    return False\n",
                                    "new": "def implemented() -> bool:\n    return True\n",
                                },
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": 'def value(total: int) -> int:\n    raise NotImplementedError("value missing")\n',
                                    "new": "def value(total: int) -> int:\n    return total\n",
                                },
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
        ]
    )
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={
            "description": "Run project tests before implementation",
            "commands": ["custom-test-command"],
            "verification": "",
            "ops": [],
        },
    )
    source_dir = ctx.orchestration_state.project_dir / "src"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "demo.py"
    source_path.write_text(
        "def implemented() -> bool:\n"
        "    return False\n"
        "\n"
        "def value(total: int) -> int:\n"
        '    raise NotImplementedError("value missing")\n',
        encoding="utf-8",
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    # P42-V17-N: the Execution runtime only ran the step; primary repair and
    # the stale-replace correction both ran on the role-owned DEBUG_REPAIR runtime.
    assert len(runtime.prompts) == 1
    assert len(debug_runtime.prompts) == 2
    assert "Failed replace_in_file targets with exact current file excerpts" in (
        debug_runtime.prompts[1]
    )
    assert "def value(total: int) -> int:" in debug_runtime.prompts[1]
    assert source_path.read_text(encoding="utf-8") == (
        "def implemented() -> bool:\n"
        "    return True\n"
        "\n"
        "def value(total: int) -> int:\n"
        "    return total\n"
    )


def test_phase7f_ops_fix_stale_replace_correction_accepts_write_file(
    db_session, tmp_path, monkeypatch
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_value",
                "error": "AssertionError: value missing",
                "returncode": 1,
            },
        ]
    )
    debug_runtime = _FakeDebugRepairRuntime(
        [
            {
                "output": json.dumps(
                    [
                        {
                            "diagnosis": "Scripted diagnosis.",
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": 'def value(store: Store) -> int:\n    raise NotImplementedError("value missing")\n',
                                    "new": "def value() -> int:\n    return 1\n",
                                }
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
            {
                "output": json.dumps(
                    [
                        {
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "write_file",
                                    "path": "src/demo.py",
                                    "content": "def value(total: int) -> int:\n    return total\n",
                                }
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
        ]
    )
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={
            "description": "Run project tests before implementation",
            "commands": ["custom-test-command"],
            "verification": "",
            "ops": [],
        },
    )
    source_dir = ctx.orchestration_state.project_dir / "src"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "demo.py"
    source_path.write_text(
        "def value(total: int) -> int:\n"
        '    raise NotImplementedError("value missing")\n',
        encoding="utf-8",
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed", result
    assert source_path.read_text(encoding="utf-8") == (
        "def value(total: int) -> int:\n    return total\n"
    )


def test_phase7f_ops_fix_stale_replace_failed_correction_is_rejected(
    db_session, tmp_path, monkeypatch
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_value",
                "error": "AssertionError: value missing",
                "returncode": 1,
            },
        ]
    )
    debug_runtime = _FakeDebugRepairRuntime(
        [
            {
                "output": json.dumps(
                    [
                        {
                            "diagnosis": "Scripted diagnosis.",
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": 'def value(store: Store) -> int:\n    raise NotImplementedError("value missing")\n',
                                    "new": "def value() -> int:\n    return 1\n",
                                }
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
            {
                "output": json.dumps(
                    [
                        {
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": 'def value(store: Store) -> int:\n    raise NotImplementedError("value missing")\n',
                                    "new": "def value() -> int:\n    return 1\n",
                                }
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
        ]
    )
    _install_role_owned_debug_runtime(monkeypatch, runtime, debug_runtime)
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={
            "description": "Run project tests before implementation",
            "commands": ["custom-test-command"],
            "verification": "",
            "ops": [],
        },
    )
    source_dir = ctx.orchestration_state.project_dir / "src"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "demo.py"
    original_source = (
        "def value(total: int) -> int:\n"
        '    raise NotImplementedError("value missing")\n'
    )
    source_path.write_text(original_source, encoding="utf-8")

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "failed"
    assert source_path.read_text(encoding="utf-8") == original_source
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir,
        ctx.session_id,
        ctx.task_id,
    )
    rejected = [
        event
        for event in events
        if event.get("event_type") == EventType.REPAIR_REJECTED
    ]
    assert (
        rejected[-1]["details"]["reason"]
        == "bounded_execution_debug_repair_ops_fix_stale_replace"
    )
    assert rejected[-1]["details"][
        "bounded_execution_debug_repair_rejection_reason"
    ] == ("stale_replace_after_correction")
    assert (
        rejected[-1]["details"]["bounded_execution_debug_repair_rejection_reason"]
        == "stale_replace_after_correction"
    )
    assert rejected[-1]["details"]["reason_architecture"] == (
        "bounded_execution_debug_repair_ops_fix_stale_replace"
    )
    assert (
        rejected[-1]["details"]["debug_repair_terminal_reason_architecture"]
        == "bounded_execution_debug_repair_ops_fix_stale_replace"
    )


def test_phase7g_diff_repair_prompt_is_used_when_capsule_available(
    db_session, tmp_path
):
    holder = {}

    def fail_after_file_change():
        source = holder["project_dir"] / "src" / "demo.py"
        source.write_text("VALUE = 2\n", encoding="utf-8")
        return {
            "status": "failed",
            "output": "FAILED tests/test_demo.py::test_value",
            "error": "AssertionError: expected 1",
            "files_changed": ["src/demo.py"],
            "returncode": 1,
        }

    runtime = _FakeRuntime(
        [
            fail_after_file_change,
            {
                "output": json.dumps(
                    [
                        {
                            "diagnosis": "Scripted diagnosis.",
                            "repair_type": "ops_fix",
                            "ops": [
                                {
                                    "op": "replace_in_file",
                                    "path": "src/demo.py",
                                    "old": "VALUE = 2\n",
                                    "new": "VALUE = 1\n",
                                }
                            ],
                            "verification_command": "python3 -m py_compile src/demo.py",
                        }
                    ]
                )
            },
            {
                "status": "success",
                "output": "fixed",
                "files_changed": ["src/demo.py"],
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )
    holder["project_dir"] = ctx.orchestration_state.project_dir
    (holder["project_dir"] / "src").mkdir(parents=True)
    (holder["project_dir"] / "src" / "demo.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "completed"
    assert "Unified diff capsule" in runtime.prompts[1]
    assert "Return a bare JSON array" in runtime.prompts[1]
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    attempted = [
        event
        for event in events
        if event["event_type"] == EventType.DEBUG_REPAIR_ATTEMPTED
    ]
    assert attempted[-1]["details"]["debug_prompt_mode"] == "phase7g_diff_repair"
    assert (
        attempted[-1]["details"]["debug_prompt_mode_architecture"]
        == "diff_scoped_debug_repair"
    )
    assert attempted[-1]["details"]["diff_capsule_primary_file"] == "src/demo.py"
    assert attempted[-1]["details"]["diff_capsule_line_count"] > 0


def test_diff_scoped_parse_failure_fails_closed_without_second_repair_request(
    db_session, tmp_path
):
    holder = {}

    def fail_after_file_change():
        source = holder["project_dir"] / "src" / "demo.py"
        source.write_text("VALUE = 2\n", encoding="utf-8")
        return {
            "status": "failed",
            "output": "FAILED tests/test_demo.py::test_value",
            "error": "AssertionError: expected 1",
            "files_changed": ["src/demo.py"],
            "returncode": 1,
        }

    runtime = _FakeRuntime(
        [
            fail_after_file_change,
            {"output": "not json first"},
            {
                "output": (
                    "[\n"
                    "  {\n"
                    '    "title": "Run focused verifier",\n'
                    '    "command": "python3 -m pytest -q -k "ok"",\n'
                    '    "verification_command": "python3 -m pytest -q -k "ok""\n'
                    "  }\n"
                    "]"
                )
            },
            {
                "status": "success",
                "output": "ok",
                "files_changed": [],
            },
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        expected_files=["src/demo.py"],
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )
    holder["project_dir"] = ctx.orchestration_state.project_dir
    (holder["project_dir"] / "src").mkdir(parents=True)
    (holder["project_dir"] / "src" / "demo.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (holder["project_dir"] / "tests").mkdir()
    (holder["project_dir"] / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "failed", result
    assert result["reason"] == "debug_parse_error"
    assert len(runtime.prompts) == 2
    assert len(runtime.responses) == 2
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    rejected = [
        event for event in events if event["event_type"] == EventType.REPAIR_REJECTED
    ]
    assert (
        rejected[-1]["details"]["bounded_execution_debug_repair_rejection_reason"]
        == "json_parse_failed"
    )
    assert rejected[-1]["details"]["compliance_retry_attempted"] is False


def test_phase7f_invalid_bounded_repair_terminalizes(db_session, tmp_path):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_import - AssertionError",
                "error": "AssertionError: missing import",
                "returncode": 1,
            },
            {"output": "```json\n[]\n```"},
        ]
    )
    ctx, execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "failed"
    assert result["reason"] == "debug_parse_error"
    assert ctx.orchestration_state.debug_repair_task_execution_ids == [execution.id]
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    rejected = [
        event for event in events if event["event_type"] == EventType.REPAIR_REJECTED
    ]
    assert rejected[-1]["details"]["debug_repair_terminal_reason"] == (
        "invalid_debug_repair_output"
    )
    assert rejected[-1]["details"]["reason_architecture"] == (
        "bounded_execution_debug_repair_output_invalid"
    )
    assert rejected[-1]["details"][
        "bounded_execution_debug_repair_rejection_reason"
    ] == ("json_parse_failed")
    assert rejected[-1]["details"]["bounded_execution_debug_repair_parsed_shape"] == {
        "type": "str",
    }
    assert (
        rejected[-1]["details"]["bounded_execution_debug_repair_raw_output_excerpt"]
        == "[]"
    )
    details = rejected[-1]["details"]
    assert details["debug_repair_request_ids"]
    assert details["request_id"] == details["debug_repair_request_ids"][-1]
    assert details["raw_response_type"] == "dict"
    assert details["normalized_response_type"] == "str"
    assert details["top_level_json_type"] == "str"
    assert details["shape_classification"] == "str"
    assert details["rejection_code"] == "json_parse_failed"
    assert details["exception_type"] == "ValueError"
    assert details["candidate_operations_extracted"] == 0
    assert details["workspace_mutation_occurred"] is False
    assert (
        rejected[-1]["details"]["bounded_execution_debug_repair_raw_output_excerpt"]
        == "[]"
    )


def test_phase7f_parse_failure_records_diagnostics_without_compliance_retry(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_import - AssertionError",
                "error": "AssertionError: missing import",
                "returncode": 1,
            },
            {"output": "not json first"},
            {"output": "```json\nnot json final\n```"},
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result["status"] == "failed"
    assert result["reason"] == "debug_parse_error"
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    rejected = [
        event for event in events if event["event_type"] == EventType.REPAIR_REJECTED
    ]
    details = rejected[-1]["details"]
    assert details["debug_repair_terminal_reason"] == "invalid_debug_repair_output"
    assert (
        details["reason_architecture"]
        == "bounded_execution_debug_repair_output_invalid"
    )
    assert details["bounded_execution_debug_repair_rejection_reason"] == (
        "json_parse_failed"
    )
    assert details["bounded_execution_debug_repair_parsed_shape"] == {"type": "str"}
    assert (
        details["bounded_execution_debug_repair_raw_output_excerpt"] == "not json first"
    )
    assert details["compliance_retry_attempted"] is False
    assert details["compliance_retry_succeeded"] is False
    assert len(runtime.prompts) == 2
    assert len(runtime.responses) == 1


def test_phase7f_missing_command_fails_closed_without_second_repair_request(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_import - AssertionError",
                "error": "AssertionError: missing import",
                "returncode": 1,
            },
            {
                "output": json.dumps(
                    [
                        {
                            "diagnosis": "Scripted diagnosis.",
                            "title": "Retry verifier",
                            "verification_command": "python -m pytest -q",
                        }
                    ]
                )
            },
            {"output": "unexpected second debug repair response"},
        ]
    )
    ctx, _execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result == {"status": "failed", "reason": "debug_parse_error"}
    assert len(runtime.prompts) == 2
    assert len(runtime.responses) == 1
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    rejected = [
        event for event in events if event["event_type"] == EventType.REPAIR_REJECTED
    ]
    assert (
        rejected[-1]["details"]["bounded_execution_debug_repair_rejection_reason"]
        == "missing_command"
    )
    assert rejected[-1]["details"]["compliance_retry_attempted"] is False


def test_phase7f_second_debug_repair_for_task_execution_is_blocked(
    db_session, tmp_path
):
    runtime = _FakeRuntime(
        [
            {
                "status": "failed",
                "output": "FAILED tests/test_demo.py::test_import - AssertionError",
                "error": "AssertionError: missing import",
                "returncode": 1,
            },
        ]
    )
    ctx, execution = _make_run_context(
        db_session,
        tmp_path,
        runtime=runtime,
        used_debug_repair=True,
        step_overrides={"commands": ["custom-test-command"], "verification": ""},
    )

    result = execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )

    assert result == {"status": "failed", "reason": "debug_repair_budget_exhausted"}
    assert len(runtime.prompts) == 1
    assert ctx.orchestration_state.debug_repair_task_execution_ids == [execution.id]
    events = read_orchestration_events(
        ctx.orchestration_state.project_dir, ctx.session_id, ctx.task_id
    )
    rejected = [
        event for event in events if event["event_type"] == EventType.REPAIR_REJECTED
    ]
    details = rejected[-1]["details"]
    assert details["reason"] == "debug_repair_budget_exhausted"
    assert details["debug_repair_scope"] == "bounded_execution_debug_repair"
    assert details["terminal_message_architecture"] == (
        "Bounded execution debug repair budget exhausted for this TaskExecution"
    )
