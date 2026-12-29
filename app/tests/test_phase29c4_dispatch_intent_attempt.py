"""Phase 29C-4 schema history."""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.models import Base


def _migrations_through_29c3():
    """Keep the historical fixture at the explicit pre-C4 boundary."""

    return tuple(
        migration
        for migration in MIGRATIONS
        if migration.version <= "034_execution_task_scheduler_claim"
    )


def test_migration_replays_and_has_new_fields_without_fabricating_rows(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29c4.db'}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE execution_task_attempts"))
            connection.execute(text("DROP TABLE execution_task_dispatch_intents"))
        # C4 predates the C5 ownership and C6B runtime-evidence migrations;
        # keep this fixture explicitly at the 29C-3/034 boundary as new
        # additive migrations are appended.
        run_schema_migrations(engine, _migrations_through_29c3())
        run_schema_migrations(engine)
        run_schema_migrations(engine)
        intent_columns = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_dispatch_intents")
        }
        attempt_columns = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_attempts")
        }
        claim_columns = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_scheduler_claims")
        }
        assert {
            "scheduler_claim_id",
            "dispatch_idempotency_key",
            "canonical_command_hash",
            "runtime_attempt_id",
            "broker_task_id",
            "dispatch_status",
            "submission_fencing_token",
        } <= intent_columns
        assert {
            "dispatch_intent_id",
            "attempt_number",
            "attempt_identity",
            "broker_task_id",
        } <= attempt_columns
        assert {"consumed_at", "consumed_dispatch_intent_id"} <= claim_columns
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM schema_migrations "
                        "WHERE version = '035_execution_task_dispatch_intent_attempt'"
                    )
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    text("SELECT COUNT(*) FROM execution_task_dispatch_intents")
                ).scalar_one()
                == 0
            )
            assert (
                connection.execute(
                    text("SELECT COUNT(*) FROM execution_task_attempts")
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_migration_adds_claim_consumption_columns_to_phase29c3_schema(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29c3-to-c4.db'}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "DROP INDEX IF EXISTS "
                    "ix_execution_task_scheduler_claims_consumed_dispatch_intent_id"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_task_scheduler_claims "
                    "DROP COLUMN consumed_dispatch_intent_id"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_task_scheduler_claims "
                    "DROP COLUMN consumed_at"
                )
            )
        run_schema_migrations(engine, _migrations_through_29c3())
        before = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_scheduler_claims")
        }
        assert "consumed_at" not in before
        run_schema_migrations(engine)
        run_schema_migrations(engine)
        after = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_scheduler_claims")
        }
        assert {"consumed_at", "consumed_dispatch_intent_id"} <= after
    finally:
        engine.dispose()
