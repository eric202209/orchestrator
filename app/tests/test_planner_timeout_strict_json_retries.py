import logging
import json
from unittest.mock import MagicMock

import pytest

from app.services.orchestration.phases.planning_flow import execute_planning_phase

from app.services.orchestration.planning.planner import PlannerService

from app.services.orchestration.types import OrchestrationRunContext

from app.services.orchestration.validation.validator import ValidatorService

from app.services.orchestration.validation.parsing import extract_structured_text


from app.tests.planner_timeout_test_helpers import _stub_read_only_discovery_provider


@pytest.fixture(autouse=True)
def _stub_discovery(monkeypatch):
    _stub_read_only_discovery_provider(monkeypatch)


def test_planning_uses_workspace_plan_json_before_strict_retry(tmp_path, monkeypatch):
    plan = [
        {
            "step_number": 1,
            "description": "Inspect current FastAPI routes",
            "commands": ["rg --files ."],
            "verification": None,
            "rollback": None,
            "expected_files": [],
        },
        {
            "step_number": 2,
            "description": "Adjust planner recovery path",
            "commands": [
                "printf 'patched\\n' > app/services/orchestration/planning/recovery.txt"
            ],
            "verification": (
                'python3 -c "import pathlib,sys; '
                "sys.exit(0 if pathlib.Path('app/services/orchestration/planning/recovery.txt').read_text() "
                "== 'patched\\n' else 1)\""
            ),
            "rollback": "rm -f app/services/orchestration/planning/recovery.txt",
            "expected_files": [
                "app/services/orchestration/planning/recovery.txt",
            ],
        },
        {
            "step_number": 3,
            "description": "Verify planner module still imports",
            "commands": [
                "python3 -m py_compile app/services/orchestration/planning/planner.py"
            ],
            "verification": "python3 -m py_compile app/services/orchestration/planning/planner.py",
            "rollback": None,
            "expected_files": [],
        },
    ]
    (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    orchestration_state = MagicMock()
    orchestration_state.project_dir = tmp_path
    orchestration_state.project_context = ""
    orchestration_state.plan = []
    orchestration_state.current_step_index = 0
    orchestration_state.reasoning_artifact = None

    runtime_service = MagicMock()
    runtime_service.get_backend_metadata.return_value = {}

    async def execute_task(*args, **kwargs):
        return {
            "status": "completed",
            "returncode": 0,
            "output": "",
            "stderr": "Recovered structured response from stderr",
            "finalAssistantVisibleText": "Validated the JSON. Plan written to `plan.json` - 7 steps",
        }

    runtime_service.execute_task = execute_task

    task = MagicMock()
    task.title = "Recover planner output"
    task.description = "Use plan.json when stdout is empty"
    task.status = None
    task.error_message = None
    task.steps = None
    task.current_step = None

    ctx = OrchestrationRunContext(
        db=MagicMock(),
        session=MagicMock(instance_id=None),
        project=MagicMock(),
        task=task,
        session_task_link=MagicMock(),
        session_id=45,
        task_id=6,
        prompt="Fix planner recovery",
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="standard",
        runs_in_canonical_baseline=False,
        orchestration_state=orchestration_state,
        runtime_service=runtime_service,
        task_service=MagicMock(),
        logger=logging.getLogger("test.planner_workspace_plan"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=MagicMock(),
    )
    ctx.error_handler.attempt_json_parsing = lambda *args, **kwargs: (
        False,
        None,
        "json parse failed",
    )

    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.append_orchestration_event",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.write_orchestration_state_snapshot",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.emit_phase_event",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._retrieve_knowledge",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.record_validation_verdict",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow.maybe_emit_divergence_detected",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._build_reasoning_artifact",
        lambda *args, **kwargs: {
            "intent": "Recover planner output from workspace file",
            "workspace_facts": ["plan.json exists in the task workspace"],
            "planned_actions": ["Use workspace plan.json instead of retrying"],
            "verification_plan": ["Validate recovered plan with the planner validator"],
        },
    )
    monkeypatch.setattr(
        ValidatorService,
        "validate_reasoning_artifact",
        classmethod(
            lambda cls, *args, **kwargs: type(
                "Verdict",
                (),
                {
                    "accepted": True,
                    "status": "accepted",
                    "reasons": [],
                },
            )()
        ),
    )
    monkeypatch.setattr(
        PlannerService,
        "find_immediate_repair_step_issues",
        staticmethod(lambda *args, **kwargs: {}),
    )
    asked = []
    monkeypatch.setattr(
        PlannerService,
        "request_plan",
        classmethod(
            lambda cls, *args, **kwargs: asked.append(1) or {"output": "see plan.json"}
        ),
    )

    result = execute_planning_phase(
        ctx=ctx,
        workspace_review={"has_existing_files": False},
        extract_structured_text=extract_structured_text,
        extract_plan_steps=lambda value: value if isinstance(value, list) else None,
        looks_like_truncated_multistep_plan=lambda text, plan: False,
        normalize_plan_with_live_logging=lambda *args, **kwargs: args[3],
        workspace_violation_error_cls=RuntimeError,
    )

    assert result == {"status": "completed"}
    assert ctx.orchestration_state.plan == plan
    assert json.loads(task.steps) == plan
    assert asked == [1]
