"""Phase 32Q-8 provider-verification ordering and command-safety regressions."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

from app.models import (
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.phases.execution_local_steps import (
    _is_simple_verification_command,
)
from app.services.orchestration.prompt_templates import OrchestrationState, StepResult
from app.services.orchestration.types import OrchestrationRunContext


_REPO_ROOT = Path(__file__).resolve().parents[2]
_Q6V_REPLAY_FIXTURE = (
    _REPO_ROOT / "app/tests/fixtures/phase32q8_provider_verification_replay.json"
)
_TASK_PROMPT = (
    "Create a utc_now helper in app/time_utils.py, use it in "
    "app/services/workspace/context_service.py, and add "
    "app/tests/test_utc_now_helper.py"
)
_CANDIDATE_PATHS = [
    "app/services/workspace/context_service.py",
    "app/tests/test_utc_now_helper.py",
    "app/time_utils.py",
]


class _RetainedResponseRuntime:
    def __init__(self, output: str) -> None:
        self.output = output
        self.calls = 0

    async def execute_task(self, _prompt, timeout_seconds=None):
        self.calls += 1
        return {"output": self.output}

    def get_backend_metadata(self):
        return {"backend": "fake", "model_family": "provider-free-replay"}


def _write_q6v_candidate(project_dir: Path) -> None:
    test_path = project_dir / "app/tests/test_utc_now_helper.py"
    source_path = project_dir / "app/time_utils.py"
    context_path = project_dir / "app/services/workspace/context_service.py"
    test_path.parent.mkdir(parents=True)
    source_path.parent.mkdir(parents=True, exist_ok=True)
    context_path.parent.mkdir(parents=True)
    (project_dir / "pytest.ini").write_text(
        "[pytest]\ntestpaths = app/tests\npythonpath = .\n",
        encoding="utf-8",
    )
    (project_dir / "pyproject.toml").write_text(
        "[tool.black]\nline-length = 88\n", encoding="utf-8"
    )
    (project_dir / ".flake8").write_bytes((_REPO_ROOT / ".flake8").read_bytes())
    test_path.write_text(
        "import pytest\n"
        "from datetime import datetime\n"
        "from app.time_utils import utc_now\n"
        "\n"
        "def test_utc_now_is_timezone_aware():\n"
        '    """Test that utc_now returns a timezone-aware datetime"""\n'
        "    result = utc_now()\n"
        "    assert result.tzinfo is not None\n"
        "    assert result.tzinfo.utcoffset(result) == datetime.timedelta(0)\n"
        "\n"
        "def test_utc_now_has_utc_offset():\n"
        '    """Test that utc_now returns UTC offset"""\n'
        "    result = utc_now()\n"
        "    assert result.utcoffset() == datetime.timedelta(0)\n"
        "\n"
        "def test_utc_now_is_reasonably_close_to_current_time():\n"
        '    """Test that utc_now result is reasonably close to current UTC time"""\n'
        "    result = utc_now()\n"
        "    now = datetime.now(datetime.timezone.utc)\n"
        "    # Allow for a reasonable time difference (e.g., 5 seconds)\n"
        "    time_diff = abs((now - result).total_seconds())\n"
        "    assert time_diff < 5\n",
        encoding="utf-8",
    )
    source_path.write_text(
        "from datetime import datetime, timezone\n"
        "\n"
        "def utc_now() -> datetime:\n"
        "    return datetime.now(timezone.utc)\n",
        encoding="utf-8",
    )
    context_source = (
        _REPO_ROOT / "app/services/workspace/context_service.py"
    ).read_text(encoding="utf-8")
    context_source = context_source.replace(
        "import json\n"
        "import logging\n"
        "from datetime import datetime\n"
        "from typing import Optional, Dict, Any, List\n\n"
        "from sqlalchemy.orm import Session as DBSession\n"
        "from sqlalchemy import func\n\n"
        "from app.models import (\n"
        "    SessionState,\n"
        "    ConversationHistory,\n"
        "    TaskCheckpoint,\n"
        ")",
        "import json\n"
        "import logging\n"
        "from datetime import datetime\n"
        "from typing import Optional, Dict, Any, List\n\n"
        "from sqlalchemy.orm import Session as DBSession\n"
        "from sqlalchemy import func\n\n"
        "from app.models import (\n"
        "    SessionState,\n"
        "    ConversationHistory,\n"
        "    TaskCheckpoint,\n"
        ")\n"
        "from app.time_utils import utc_now",
        1,
    )
    context_source = context_source.replace(
        '"exported_at": datetime.utcnow().isoformat(),',
        '"exported_at": utc_now().isoformat(),',
        1,
    )
    context_source = context_source.replace("from datetime import datetime", "", 1)
    context_path.write_text(context_source, encoding="utf-8")


def _seed_context(db_session, tmp_path: Path, response: str):
    project_dir = tmp_path / "candidate"
    snapshot_context = tmp_path / "snapshot/app/services/workspace/context_service.py"
    snapshot_context.parent.mkdir(parents=True)
    snapshot_context.write_bytes(
        (_REPO_ROOT / "app/services/workspace/context_service.py").read_bytes()
    )
    _write_q6v_candidate(project_dir)
    fixture = json.loads(_Q6V_REPLAY_FIXTURE.read_text(encoding="utf-8"))
    plan = fixture["plan"]
    state = OrchestrationState(
        session_id="1",
        task_description=_TASK_PROMPT,
        project_name="phase32q8",
        task_id=1,
        plan=plan,
    )
    state._project_dir_override = str(project_dir)
    state.execution_results = [
        StepResult(step_number=1, status="success", files_changed=_CANDIDATE_PATHS)
    ]

    identity = str(tmp_path.name)
    project = Project(name=f"Q8 Project {identity}", workspace_path=str(project_dir))
    db_session.add(project)
    db_session.flush()
    session = SessionModel(
        project_id=project.id,
        name=f"Q8 Session {identity}",
        status="running",
        is_active=True,
        execution_mode="manual",
    )
    task = Task(
        project_id=project.id,
        title="Q8 Task",
        description=_TASK_PROMPT,
        status=TaskStatus.RUNNING,
        task_subfolder="task-q8",
    )
    db_session.add_all([session, task])
    db_session.flush()
    link = SessionTask(
        session_id=session.id, task_id=task.id, status=TaskStatus.RUNNING
    )
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.RUNNING,
    )
    db_session.add_all([link, execution])
    db_session.commit()

    runtime = _RetainedResponseRuntime(response)
    ctx = OrchestrationRunContext(
        db=db_session,
        session=session,
        project=project,
        task=task,
        session_task_link=link,
        session_id=session.id,
        task_id=task.id,
        prompt=_TASK_PROMPT,
        timeout_seconds=120,
        execution_profile="full_lifecycle",
        validation_profile="implementation",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=runtime,
        task_service=SimpleNamespace(),
        logger=logging.getLogger("phase32q8-test"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=SimpleNamespace(),
        task_execution_id=execution.id,
        restore_workspace_snapshot_if_needed=lambda reason: None,
        completion_repair_budget=2,
    )
    return ctx, runtime


def test_existing_verification_command_safety_authority_accepts_focused_pytest_only(
    tmp_path,
):
    valid = [
        "pytest -q app/tests/test_example.py",
        "python -m pytest app/tests/test_example.py",
        f"{Path(__import__('sys').executable)} -m pytest app/tests/test_example.py",
        ".venv/bin/python3 -m pytest app/tests/test_example.py",
    ]
    invalid = [
        "",
        "echo unsupported",
        "pytestevil -q",
        "python -m pytestevil app/tests/test_example.py",
        "npm run buildanything",
        "pytest -q; echo chained",
        "pytest -q | tee output.txt",
        "pytest -q > output.txt",
        "pytest -q $(echo app/tests)",
        "pytest ../../outside.py",
        "/bin/sh -c true",
    ]

    assert all(
        _is_simple_verification_command(command, project_dir=tmp_path)
        for command in valid
    )
    assert not any(
        _is_simple_verification_command(command, project_dir=tmp_path)
        for command in invalid
    )
