"""Narrow regressions for the Phase 31C-R1 corrective seams."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from scripts.maintenance.phase31_certification_facts import (
    assemble_repair_telemetry_from_live_run,
    assemble_timing_facts_from_live_run,
)


def test_certification_helpers_expose_structured_repair_and_plan_timing(monkeypatch):
    base = datetime(2026, 7, 26, 13, 0, tzinfo=timezone.utc)
    entries = [
        SimpleNamespace(
            id=1,
            created_at=base,
            message="unrelated prose must not be parsed",
            log_metadata=json.dumps({"phase": "planning"}),
        ),
        SimpleNamespace(
            id=2,
            created_at=base.replace(second=12),
            message="planning completed",
            log_metadata=json.dumps({"phase": "planning", "steps": 2}),
        ),
        SimpleNamespace(
            id=3,
            created_at=base.replace(second=15),
            message="repair completed",
            log_metadata=json.dumps(
                {
                    "phase": "planning",
                    "attempt": "repair",
                    "duration_seconds": 2.5,
                    "repair_attempts": 1,
                }
            ),
        ),
        SimpleNamespace(
            id=4,
            created_at=base.replace(second=16),
            message="final repair outcome",
            log_metadata=json.dumps(
                {
                    "phase": "planning",
                    "repair_attempt_count": 1,
                    "target_outcomes": {
                        "weak_verification": {
                            "target_final_status": "RESOLVED",
                            "repair_outcome_consistent": True,
                        }
                    },
                }
            ),
        ),
    ]
    monkeypatch.setattr(
        "scripts.maintenance.phase31_certification_facts._completion_log_entries",
        lambda db, session_id, task_id: entries,
    )

    timings = assemble_timing_facts_from_live_run(object(), session_id=1, task_id=2)
    telemetry = assemble_repair_telemetry_from_live_run(
        object(), session_id=1, task_id=2
    )

    assert timings["time_to_valid_plan_seconds"] == 12.0
    assert timings["planning_repair_durations_seconds"] == [2.5]
    assert [item["event"] for item in telemetry] == [
        "planning_repair_completed",
        "planning_repair_outcome_final",
    ]
    assert (
        telemetry[1]["metadata"]["target_outcomes"]["weak_verification"][
            "repair_outcome_consistent"
        ]
        is True
    )
