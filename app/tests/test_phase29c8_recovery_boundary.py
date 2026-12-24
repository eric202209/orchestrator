"""Focused Phase 29C-8 recovery and replacement-attempt tests."""

from __future__ import annotations


from sqlalchemy import create_engine, inspect, text

from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.models import Base


def test_recovery_migration_is_additive_replay_safe_and_creates_no_history(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29c8.db'}")
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    run_schema_migrations(engine)
    inspector = inspect(engine)
    assert {
        "execution_task_recovery_inputs",
        "execution_task_recovery_authorizations",
    } <= set(inspector.get_table_names())
    assert {
        "predecessor_attempt_id",
        "recovery_authorization_id",
        "strategy_parameter_hash",
    } <= {column["name"] for column in inspector.get_columns("execution_task_attempts")}
    with engine.connect() as connection:
        assert (
            connection.execute(
                __import__("sqlalchemy").text(
                    "SELECT COUNT(*) FROM execution_task_recovery_inputs"
                )
            ).scalar_one()
            == 0
        )
        assert (
            connection.execute(
                __import__("sqlalchemy").text(
                    "SELECT COUNT(*) FROM execution_task_recovery_authorizations"
                )
            ).scalar_one()
            == 0
        )
    engine.dispose()


def test_recovery_migration_rebuild_preserves_pre_phase_attempts(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29c8-preserve.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE execution_task_runtime_leases"))
        connection.execute(text("DROP TABLE execution_task_runtime_starts"))
        connection.execute(text("DROP TABLE execution_task_attempt_outcomes"))
        connection.execute(text("DROP TABLE execution_task_attempts"))
    pre_recovery = tuple(
        migration
        for migration in MIGRATIONS
        if migration.version <= "038_execution_task_validation_contract"
    )
    run_schema_migrations(engine, pre_recovery)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO execution_task_attempts "
                "(id, execution_plan_id, execution_task_id, dispatch_intent_id, "
                "attempt_number, attempt_identity, broker_task_id, attempt_status, "
                "created_at) VALUES (1, 1, 1, 1, 1, 'legacy-attempt', "
                "'legacy-broker', 'submitted', '2026-07-23T00:00:00')"
            )
        )
    run_schema_migrations(engine)
    run_schema_migrations(engine)
    with engine.connect() as connection:
        assert connection.execute(
            text(
                "SELECT attempt_identity, broker_task_id "
                "FROM execution_task_attempts WHERE id = 1"
            )
        ).one() == ("legacy-attempt", "legacy-broker")
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM execution_task_recovery_inputs")
            ).scalar_one()
            == 0
        )
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM execution_task_recovery_authorizations")
            ).scalar_one()
            == 0
        )
    engine.dispose()
