"""Phase 10S: Runtime boundary enforcement tests."""

from __future__ import annotations

# --------------------------------------------------------------------------- #
# D3 — DB schema and repair governor                                           #
# --------------------------------------------------------------------------- #


def test_repair_churn_stopped_column_exists():
    from app.models import Session as SessionModel

    columns = {c.key for c in SessionModel.__table__.columns}
    assert "repair_churn_stopped" in columns, (
        "Session model is missing 'repair_churn_stopped' column. "
        "Run migration 016_session_repair_churn."
    )
    assert (
        "repair_churn_trigger" in columns
    ), "Session model is missing 'repair_churn_trigger' column."


def test_historical_execution_failures_do_not_gate_fresh_completion_budget():
    from app.services.orchestration.phases import completion_flow

    # The Completion decision now uses its current attempt's repair budget and
    # finding-repeat check. Historical TaskExecution totals are not admission
    # authority for this repair opportunity.
    assert not hasattr(completion_flow, "check_repair_churn")
