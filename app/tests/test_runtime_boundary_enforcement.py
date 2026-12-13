"""Phase 10S: Runtime boundary enforcement tests."""

from __future__ import annotations

from unittest.mock import MagicMock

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


def _make_db_stub(failed_count: int):
    """Return a minimal DB stub that returns failed_count for TaskExecution queries."""
    from app.models import TaskExecution, TaskStatus

    query_result = MagicMock()
    query_result.count.return_value = failed_count

    db = MagicMock()

    def _query(model):
        m = MagicMock()
        m.filter.return_value = query_result
        return m

    db.query.side_effect = _query
    return db


def test_repair_governor_fires_on_same_signature_repeat():
    from app.services.orchestration.execution.repair_governor import check_repair_churn

    db = _make_db_stub(failed_count=3)
    should_stop, trigger = check_repair_churn(
        db, session_id=1, task_id=1, completion_repair_attempts=0
    )
    assert should_stop is True
    assert trigger == "same_signature_repeat"


def test_repair_governor_fires_on_strategy_pivot_without_progress():
    from app.services.orchestration.execution.repair_governor import check_repair_churn

    db = _make_db_stub(failed_count=1)
    should_stop, trigger = check_repair_churn(
        db, session_id=1, task_id=1, completion_repair_attempts=2
    )
    assert should_stop is True
    assert trigger == "strategy_pivot_without_progress"


def test_repair_governor_fires_on_constrained_lane_streak():
    from app.services.orchestration.execution.repair_governor import check_repair_churn

    db = _make_db_stub(failed_count=2)
    should_stop, trigger = check_repair_churn(
        db,
        session_id=1,
        task_id=1,
        completion_repair_attempts=0,
        model_lane_label="local_constrained",
    )
    assert should_stop is True
    assert trigger == "constrained_lane_repair_failure_streak"


def test_repair_governor_does_not_fire_below_threshold():
    from app.services.orchestration.execution.repair_governor import check_repair_churn

    db = _make_db_stub(failed_count=1)
    should_stop, trigger = check_repair_churn(
        db,
        session_id=1,
        task_id=1,
        completion_repair_attempts=1,
        model_lane_label="hosted_openai",
    )
    assert should_stop is False
    assert trigger is None


def test_repair_governor_does_not_fire_constrained_lane_below_threshold():
    from app.services.orchestration.execution.repair_governor import check_repair_churn

    db = _make_db_stub(failed_count=1)
    should_stop, trigger = check_repair_churn(
        db,
        session_id=1,
        task_id=1,
        completion_repair_attempts=0,
        model_lane_label="local_constrained",
    )
    assert should_stop is False
    assert trigger is None
