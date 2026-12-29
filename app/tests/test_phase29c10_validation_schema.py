"""Phase 29C-10 schema history."""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

from app.db_migrations import run_schema_migrations
from app.models import Base


def test_schema_authority_migration_is_fresh_and_replay_safe(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'schema-migration.db'}")
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    run_schema_migrations(engine)
    with engine.connect() as connection:
        assert "execution_validation_schemas" in inspect(engine).get_table_names()
        assert (
            connection.execute(
                text(
                    "SELECT COUNT(*) FROM schema_migrations "
                    "WHERE version = '043_execution_validation_schema_authority'"
                )
            ).scalar_one()
            == 1
        )
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM execution_validation_schemas")
            ).scalar_one()
            == 0
        )
    engine.dispose()
