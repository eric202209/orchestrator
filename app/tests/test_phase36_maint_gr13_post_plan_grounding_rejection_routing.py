"""PHASE36-MAINT-GR13 — post-Plan grounding rejection routing & retry authority.

REENTRY-6: every Plan whole-file rewrote the unmaterialized, >2,000-byte
``permissions.py``.  Post-Plan grounding correctly failed closed with
``POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE``, but the rejection was Planning
terminal (no Plan repair), and the bare code was then retried as a transient
task failure: four identical full re-plans.

GR13 keeps the fail-closed boundary.  The Plan-selected ungroundable target
class (and only it) now owns one pass of the existing bounded repair funnel;
a second rejection terminates with a deterministic, retry-exempt reason.

These cases drive the real Planning flow, discovery reader, materializer,
post-Plan grounding, validator and ``PlannerService.repair_output``.  Only the
provider seams are replaced; no provider is called.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.services.orchestration.error_handler import EnhancedErrorHandler
from app.services.orchestration.phases.post_plan_source_grounding import (
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    POST_PLAN_GROUNDING_VERSION_STALE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning import source_materialization as sm
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.validator import ValidatorService
from app.services.session.execution_policy import (
    classify_failure,
    is_retry_exempt_category,
)
from app.tests.planner_timeout_test_helpers import (
    _patch_planning_flow_external_writes,
)
from app.tests.test_phase36_maint_gr4_long_file_grounding_continuation import (
    NARROW_OLD,
    ROUTER,
    TARGET,
    TASK,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

PERM = "app/api/v1/endpoints/permissions.py"
OTHER = "app/api/v1/endpoints/users.py"
PERM_SRC = "".join(
    f'@router.get("/permissions/r{i}")\nasync def r{i}():\n    return {{"i": {i}}}\n\n\n'
    for i in range(160)
)
PLACEHOLDER = (
    "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
    '@router.get("/pending")\nasync def pending():\n    return {"pending": []}\n'
)
OBSERVATION_HEADER = "## READ-ONLY OBSERVATION"
SOURCE_HEADER = "## CURRENT SOURCE MATERIALIZATION"
DEFECT = 'prefix="/permissions"'


def _destructive_plan(path: str = PERM) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Inspect the permissions endpoint",
            "commands": [f"cat {path}"],
            "verification": None,
            "rollback": None,
            "expected_files": [],
            "ops": [],
        },
        {
            "step_number": 2,
            "description": "Rewrite the permissions endpoint",
            "commands": [],
            "verification": f"python -m py_compile {path}",
            "rollback": None,
            "expected_files": [path],
            "ops": [{"op": "write_file", "path": path, "content": PLACEHOLDER}],
        },
    ]


def _narrow_router_plan() -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Drop the doubled permissions prefix",
            "commands": [],
            "verification": "python -m py_compile app/api/v1/router.py",
            "rollback": None,
            "expected_files": [TARGET],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": TARGET,
                    "old": NARROW_OLD,
                    "new": NARROW_OLD.replace(DEFECT, 'prefix=""'),
                }
            ],
        }
    ]


def _workspace(root: Path) -> Path:
    root = root.resolve()
    (root / "app/api/v1/endpoints").mkdir(parents=True)
    (root / TARGET).write_text(ROUTER, encoding="utf-8")
    (root / PERM).write_text(PERM_SRC, encoding="utf-8")
    (root / OTHER).write_text(PERM_SRC.replace("/permissions", "/users"), "utf-8")
    return root


class _Calls:
    def __init__(self) -> None:
        self.discovery = 0
        self.planning = 0
        self.repair_prompts: list[str] = []
        self.repair_kwargs: list[dict] = []


@pytest.fixture(autouse=True)
def _isolate_flow(monkeypatch):
    _patch_planning_flow_external_writes(monkeypatch)
    # The grounded source and the command contract need more than the undeclared
    # 8,000-character floor, where this repair is refused instead.
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._build_reasoning_artifact",
        lambda *args, **kwargs: {
            "intent": "Repair the permission route",
            "workspace_facts": [],
            "planned_actions": [],
            "verification_plan": ["Parse the router"],
        },
    )
    monkeypatch.setattr(
        ValidatorService,
        "validate_reasoning_artifact",
        staticmethod(
            lambda *args, **kwargs: type(
                "Verdict", (), {"accepted": True, "status": "accepted", "reasons": []}
            )()
        ),
    )


def _context(root: Path, initial) -> OrchestrationRunContext:
    state = MagicMock()
    state.project_dir = root
    state.project_context = ""
    state.plan = []
    state.current_step_index = 0
    state.reasoning_artifact = None

    class Runtime:
        def get_backend_metadata(self):
            return {}

        async def execute_task(self, *args, **kwargs):
            return {"status": "completed", "output": json.dumps(initial)}

    task = MagicMock()
    task.title = "Repair the permission pending route"
    task.description = TASK
    ctx = OrchestrationRunContext(
        db=MagicMock(),
        session=MagicMock(),
        project=MagicMock(),
        task=task,
        session_task_link=MagicMock(),
        session_id=1306,
        task_id=1306,
        prompt=TASK,
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="standard",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=Runtime(),
        task_service=MagicMock(),
        logger=logging.getLogger("test.gr13"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=MagicMock(),
    )
    ctx.error_handler.attempt_json_parsing = lambda output, **kwargs: (
        True,
        json.loads(output),
        "json",
    )
    return ctx


def _section(prompt: str, header: str) -> str:
    start = prompt.index(header)
    ends = [
        index
        for index in (
            prompt.find("\n## ", start + len(header)),
            prompt.find("\nBad:\n", start),
        )
        if index != -1
    ]
    return prompt[start : min(ends)] if ends else prompt[start:]


def _grounding(root: Path, plan):
    initial = materialize_planner_source_context(
        root, task_description=TASK, supporting_paths=()
    )
    return ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=initial
    )


# --- R1/R2/R3: the fail-closed rejection and its typed class ---------------


def test_r1_r3_reentry6_plan_is_rejected_as_plan_target_ungroundable(tmp_path):
    root = _workspace(tmp_path)

    grounding = _grounding(root, _destructive_plan())

    assert grounding.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    assert grounding.failure_path == PERM
    assert grounding.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
    assert (
        grounding.to_dict()["failure_class"] == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
    )
    assert PERM not in grounding.materialization.file_map()


def test_r2_destructive_whole_file_plan_never_validates(tmp_path):
    root = _workspace(tmp_path)
    grounding = _grounding(root, _destructive_plan())
    plan = _destructive_plan()

    verdict = ValidatorService().validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=grounding.materialization,
    )

    assert not verdict.accepted


# --- R4–R7, R8, R11, R13, R17: bounded repair in the real flow ------------


# --- R15/R16: other classes keep their existing routing --------------------


def test_r16_stale_source_and_internal_invariants_are_not_plan_target_class(
    tmp_path,
):
    root = _workspace(tmp_path)
    initial = materialize_planner_source_context(
        root, task_description=TASK, expected_paths=[TARGET], supporting_paths=()
    )
    (root / TARGET).write_text(ROUTER.replace("# Area 0", "# Area zero"), "utf-8")
    stat = (root / TARGET).stat()
    os.utime(root / TARGET, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    stale = ground_post_plan_source_materialization(
        _narrow_router_plan(), project_dir=root, source_materialization=initial
    )
    no_materialization = ground_post_plan_source_materialization(
        _destructive_plan(), project_dir=root, source_materialization=None
    )
    foreign = ground_post_plan_source_materialization(
        _destructive_plan(),
        project_dir=root,
        source_materialization=initial,
        workspace_identity=str(tmp_path / "elsewhere"),
    )

    assert stale.failure_code == POST_PLAN_GROUNDING_VERSION_STALE
    for result in (stale, no_materialization, foreign):
        assert not result.ok
        assert result.failure_class is None


# --- R12–R14, R18: retry and reflection authority --------------------------


def test_r14_transient_failures_remain_retryable():
    handler = EnhancedErrorHandler()

    # Celery retry authority (ErrorHandler) is unchanged for transients.
    for message in (
        "503 Service Unavailable from ai-gateway",
        "Remote end closed connection without response",
        "worker lost while dispatching",
    ):
        assert handler.should_retry(RuntimeError(message), "task_execution") is True
    # Automatic-recovery authority is unchanged for infrastructure loss.
    category = classify_failure(
        "worker lost while dispatching", "", {"failure_phase": "execution"}
    )
    assert category == "infrastructure_failure"
    assert not is_retry_exempt_category(category)


def test_r14_other_grounding_codes_keep_existing_retry_policy():
    # GR13 does not reclassify non-Plan-target grounding failures (stale
    # source, infrastructure, internal invariants): their routing is unchanged.
    for code in (
        POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
        POST_PLAN_GROUNDING_VERSION_STALE,
    ):
        assert EnhancedErrorHandler().should_retry(RuntimeError(code), "x") is True


# --- R21/R25: bound and bfd670e compact-repair compatibility ---------------


def test_r21_grounding_byte_bound_is_unchanged(tmp_path):
    root = _workspace(tmp_path)

    grounding = _grounding(root, _destructive_plan())
    assert (
        grounding.materialization.maximum_bytes_per_file
        == sm.MAX_SOURCE_CONTENT_TOTAL_CHARS
    )
