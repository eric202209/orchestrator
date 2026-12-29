"""Phase 29C-3 schema history."""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.models import Base


def test_scheduler_claim_migration_replays_and_matches_fresh_schema(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29c3.db'}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE execution_task_scheduler_claims"))
        # Preserve the C3 fixture boundary through C4 while excluding C5/C6B.
        run_schema_migrations(engine, MIGRATIONS[:-3])
        run_schema_migrations(engine)
        run_schema_migrations(engine)
        columns = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_scheduler_claims")
        }
        assert {
            "id",
            "execution_plan_id",
            "execution_task_id",
            "project_id",
            "planning_session_id",
            "scheduler_id",
            "idempotency_key",
            "command_payload",
            "canonical_command_hash",
            "fencing_token",
            "claim_status",
            "expires_at",
            "release_idempotency_key",
        } <= columns
        assert inspect(engine).has_table("execution_task_scheduler_claims")
        with engine.connect() as connection:
            applied = connection.execute(
                text(
                    "SELECT COUNT(*) FROM schema_migrations "
                    "WHERE version = '034_execution_task_scheduler_claim'"
                )
            ).scalar_one()
        assert applied == 1
    finally:
        engine.dispose()
