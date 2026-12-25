"""PHASE34-PER1: Planning repair evidence reachability, identity and durability.

PFC1 proved three defects in the existing failed-repair triplet mechanism:

A. reachability -- the budgeted Bootstrap rejection consumed a rejected repair
   candidate and returned "continue" without persisting its triplet, and the
   retry budget then opened the planning circuit breaker before the terminal
   no-budget writer was reached;
B. join identity -- the Planner recorded the pending triplet under its local
   no-output retry counter (always 1) while arbitration looked it up under the
   orchestration consecutive-failure count, so the lookup missed silently;
C. lifetime -- the artifact was written beneath the Runtime Workspace and was
   destroyed by normal Runtime disposal.

These tests are provider-free and assert the repaired behaviour only. They do
not assert any Planning-content decision.
"""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from app.services.orchestration.planning import repair_evidence
from app.services.orchestration.planning.repair_evidence import (
    record_pending_planning_repair_triplet,
    write_failed_planning_repair_triplet,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.workspace.control_state_paths import (
    FAMILY_PLANNING_REPAIR_EVIDENCE,
    ControlStateLocation,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _previous_plan() -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Write the source and its test",
            "commands": [],
            "verification": "python -m pytest -q",
            "rollback": None,
            "expected_files": ["src/app.py", "tests/test_app.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/app.py",
                    "content": "def answer():\n    return 42\n",
                },
                {
                    "op": "append_file",
                    "path": "tests/test_app.py",
                    "content": "def test_answer():\n    assert answer() == 42\n",
                },
            ],
        }
    ]


def _repaired_plan() -> list[dict]:
    """Repaired candidate that dropped the test operation."""
    return [
        {
            "step_number": 1,
            "description": "Write the source",
            "commands": [],
            "verification": "",
            "rollback": None,
            "expected_files": ["src/app.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/app.py",
                    "content": "def answer():\n    return 42\n",
                }
            ],
        }
    ]


def _record_pending(
    *, runtime_workspace: Path, repair_attempt: int, session_id=7, task_id=9
) -> None:
    record_pending_planning_repair_triplet(
        project_dir=runtime_workspace,
        session_id=session_id,
        task_id=task_id,
        evidence_seq=repair_attempt,
        previous_plan_text=json.dumps(_previous_plan()),
        repair_prompt=(
            f"Repair attempt {repair_attempt}. Preserve valid steps. "
            "tests/test_app.py must remain."
        ),
        repaired_plan_text=json.dumps(_repaired_plan()),
        metadata={"repair_attempt_marker": repair_attempt},
    )


def _durable_root(tmp_path: Path) -> ControlStateLocation:
    """An identity-aware control-state location on a separate durable root."""
    control_root = tmp_path / "runtime" / "control" / "projects" / "125"
    control_root.mkdir(parents=True, exist_ok=True)
    return ControlStateLocation(
        legacy_root=tmp_path / "legacy",
        project_id=125,
        control_root=control_root,
    )


def _runtime_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "runtime" / "tasks" / "125" / "335"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _make_ctx(
    *,
    tmp_path: Path,
    plan: list,
    session_id: int = 7,
    task_id: int = 9,
) -> Any:
    task = SimpleNamespace(
        title="Bootstrap task",
        description="Bootstrap the first task",
        plan_position=1,
        status=None,
        error_message=None,
    )
    orchestration_state = SimpleNamespace(
        plan=plan,
        project_dir=_runtime_workspace(tmp_path),
        project_context="",
        status=None,
        abort_reason=None,
        reasoning_artifact=None,
    )
    return SimpleNamespace(
        task=task,
        orchestration_state=orchestration_state,
        prompt="Bootstrap the first task",
        execution_profile="full_lifecycle",
        validation_severity="standard",
        workflow_profile=None,
        workflow_stage=None,
        session_id=session_id,
        task_id=task_id,
        task_execution_id=None,
        session_instance_id=None,
        logger=logging.getLogger("test.per1"),
        emit_live=MagicMock(),
        db=MagicMock(),
        restore_workspace_snapshot_if_needed=None,
        session_task_link=None,
        session=None,
        runtime_service=MagicMock(),
        workflow_phases=[],
        workspace_has_existing_files=False,
        planner_contract=None,
        planner_source_materialization=None,
        planning_repair_evidence_seq=0,
        control_state_location=_durable_root(tmp_path),
    )


def _evidence_dir(tmp_path: Path) -> Path:
    return _durable_root(tmp_path).control_root / FAMILY_PLANNING_REPAIR_EVIDENCE


def _bootstrap_failing_verdict(project_dir: Path) -> Any:
    return ValidatorService.validate_plan(
        _repaired_plan(),
        output_text="[]",
        task_prompt="Bootstrap CLI",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
        is_first_ordered_task=True,
    )


def _null_repair(*_args, **_kwargs) -> dict:
    return {"output": "[]", "error": None}


# ---------------------------------------------------------------------------
# 1-3: pending -> failed write for each attempt, without collision
# ---------------------------------------------------------------------------


def test_repair_one_and_two_each_persist_their_own_artifact(tmp_path):
    workspace = _runtime_workspace(tmp_path)
    location = _durable_root(tmp_path)

    written = []
    for attempt in (1, 2):
        _record_pending(runtime_workspace=workspace, repair_attempt=attempt)
        ref = write_failed_planning_repair_triplet(
            project_dir=workspace,
            control_state_location=location,
            session_id=7,
            task_id=9,
            evidence_seq=attempt,
            repair_attempt=attempt,
            previous_plan=_previous_plan(),
            repaired_plan=_repaired_plan(),
            repaired_output_text=json.dumps(_repaired_plan()),
            arbitration={"arbitration_action": "bootstrap_contract_repair"},
        )
        assert ref is not None, f"repair attempt {attempt} produced no artifact"
        written.append(ref["artifact_path"])

    assert written[0] != written[1], "repair #1 and #2 artifacts collided"
    files = sorted(p.name for p in _evidence_dir(tmp_path).iterdir())
    assert files == [
        "session_7_task_9_repair_attempt_1_failed.json",
        "session_7_task_9_repair_attempt_2_failed.json",
    ]

    for attempt, path in zip((1, 2), written):
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        assert payload["repair_attempt"] == attempt
        assert payload["metadata"]["repair_attempt_marker"] == attempt


# ---------------------------------------------------------------------------
# 4-5: exact identity only -- no fuzzy or "latest pending" consumption
# ---------------------------------------------------------------------------


def test_wrong_identity_does_not_consume_another_pending_record(tmp_path):
    workspace = _runtime_workspace(tmp_path)
    location = _durable_root(tmp_path)
    _record_pending(runtime_workspace=workspace, repair_attempt=1)

    missed = write_failed_planning_repair_triplet(
        project_dir=workspace,
        control_state_location=location,
        session_id=7,
        task_id=9,
        evidence_seq=2,
        repair_attempt=2,
        previous_plan=_previous_plan(),
        repaired_plan=_repaired_plan(),
        repaired_output_text="[]",
        arbitration={"arbitration_action": "reject_bootstrap_contract_no_budget"},
    )
    assert missed is None
    assert not _evidence_dir(tmp_path).exists()

    # The attempt-1 record must still be intact and still claimable.
    claimed = write_failed_planning_repair_triplet(
        project_dir=workspace,
        control_state_location=location,
        session_id=7,
        task_id=9,
        evidence_seq=1,
        repair_attempt=1,
        previous_plan=_previous_plan(),
        repaired_plan=_repaired_plan(),
        repaired_output_text="[]",
        arbitration={"arbitration_action": "reject_bootstrap_contract_no_budget"},
    )
    assert claimed is not None
    assert claimed["artifact_path"].endswith(
        "session_7_task_9_repair_attempt_1_failed.json"
    )


def test_no_latest_pending_or_fuzzy_lookup_fallback_exists(tmp_path):
    source = inspect.getsource(repair_evidence)
    store_uses = [
        line.strip()
        for line in source.splitlines()
        if "_PENDING_TRIPLETS" in line and "Dict[" not in line
    ]
    assert store_uses == [
        "_PENDING_TRIPLETS[key] = {",
        "pending = _PENDING_TRIPLETS.pop(key, None)",
    ], f"pending store is no longer keyed exactly: {store_uses}"
    for forbidden in ("popitem", "next(iter(_PENDING", "for key in _PENDING"):
        assert (
            forbidden not in source
        ), f"repair_evidence gained a non-exact lookup construct: {forbidden}"

    workspace = _runtime_workspace(tmp_path)
    _record_pending(runtime_workspace=workspace, repair_attempt=1)
    # A different session/task must never claim this record.
    assert (
        write_failed_planning_repair_triplet(
            project_dir=workspace,
            control_state_location=_durable_root(tmp_path),
            session_id=8,
            task_id=9,
            evidence_seq=1,
            repair_attempt=1,
            previous_plan=[],
            repaired_plan=[],
            repaired_output_text="[]",
            arbitration={},
        )
        is None
    )


# ---------------------------------------------------------------------------
# 6-8: reachability
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 9-10: pre-existing writers stay green
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 11-13: durability
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 14-15: redaction and deterministic duplicate handling
# ---------------------------------------------------------------------------


def test_redaction_remains_active(tmp_path):
    workspace = _runtime_workspace(tmp_path)
    record_pending_planning_repair_triplet(
        project_dir=workspace,
        session_id=7,
        task_id=9,
        evidence_seq=1,
        previous_plan_text=json.dumps(_previous_plan()),
        repair_prompt="Authorization: Bearer abc.def OPENAI_API_KEY=sk-per1secret1234",
        repaired_plan_text=json.dumps(_repaired_plan()),
        metadata={"api_key": "sk-anotherper1secret9999"},
    )
    ref = write_failed_planning_repair_triplet(
        project_dir=workspace,
        control_state_location=_durable_root(tmp_path),
        session_id=7,
        task_id=9,
        evidence_seq=1,
        repair_attempt=1,
        previous_plan=_previous_plan(),
        repaired_plan=_repaired_plan(),
        repaired_output_text="[]",
        arbitration={"arbitration_action": "reject_after_retry"},
    )
    assert ref["redacted"] is True
    serialized = Path(ref["artifact_path"]).read_text(encoding="utf-8")
    assert "sk-per1secret1234" not in serialized
    assert "sk-anotherper1secret9999" not in serialized
    assert "abc.def" not in serialized
    assert "<redacted>" in serialized


def test_duplicate_persist_of_one_identity_is_deterministic(tmp_path):
    workspace = _runtime_workspace(tmp_path)
    location = _durable_root(tmp_path)
    _record_pending(runtime_workspace=workspace, repair_attempt=1)
    _record_pending(runtime_workspace=workspace, repair_attempt=2)

    first = write_failed_planning_repair_triplet(
        project_dir=workspace,
        control_state_location=location,
        session_id=7,
        task_id=9,
        evidence_seq=1,
        repair_attempt=1,
        previous_plan=_previous_plan(),
        repaired_plan=_repaired_plan(),
        repaired_output_text="[]",
        arbitration={"arbitration_action": "reject_after_retry"},
    )
    before = Path(first["artifact_path"]).read_text(encoding="utf-8")

    # A second write of the same identity is a no-op, and must not reach into
    # a different attempt's pending record.
    assert (
        write_failed_planning_repair_triplet(
            project_dir=workspace,
            control_state_location=location,
            session_id=7,
            task_id=9,
            evidence_seq=1,
            repair_attempt=1,
            previous_plan=[],
            repaired_plan=[],
            repaired_output_text="[]",
            arbitration={"arbitration_action": "reject_after_retry"},
        )
        is None
    )
    assert Path(first["artifact_path"]).read_text(encoding="utf-8") == before

    # Attempt 2 is untouched and still claimable.
    second = write_failed_planning_repair_triplet(
        project_dir=workspace,
        control_state_location=location,
        session_id=7,
        task_id=9,
        evidence_seq=2,
        repair_attempt=2,
        previous_plan=_previous_plan(),
        repaired_plan=_repaired_plan(),
        repaired_output_text="[]",
        arbitration={"arbitration_action": "reject_after_retry"},
    )
    assert second is not None
    assert second["artifact_path"] != first["artifact_path"]


# ---------------------------------------------------------------------------
# The exact PFC1 mismatch shape, and evidence-failure semantics
# ---------------------------------------------------------------------------
