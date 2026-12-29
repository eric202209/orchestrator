"""Phase 29C-1 schema history and the guard on historical task records."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.models import Base


def _migrations_through_29b3():
    """Keep the historical fixture at the explicit pre-C1 boundary."""

    return tuple(
        migration
        for migration in MIGRATIONS
        if migration.version <= "032_execution_commit_command"
    )


def test_production_execution_task_lifecycle_writes_are_boundary_local():
    app_root = Path(__file__).parents[1]
    for path in app_root.rglob("*.py"):
        if "/tests/" in str(path):
            continue
        source = path.read_text(encoding="utf-8")
        if "ExecutionTask" not in source:
            continue
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr in {
                    "status",
                    "state_version",
                }:
                    raise AssertionError(
                        f"direct ExecutionTask lifecycle assignment in {path}: "
                        f"{target.attr}"
                    )


def test_migration_adds_lifecycle_column_and_table_to_phase29b_schema(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29b.db'}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE execution_task_transitions"))
            connection.execute(
                text("ALTER TABLE execution_tasks DROP COLUMN state_version")
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_tasks DROP COLUMN "
                    "validation_contract_status"
                )
            )
            connection.execute(
                text(
                    "DROP INDEX IF EXISTS " "ix_execution_tasks_validation_contract_id"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_tasks DROP COLUMN " "validation_contract_id"
                )
            )
            connection.execute(
                text(
                    "DROP INDEX IF EXISTS "
                    "ix_execution_plans_validation_contract_set_hash"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_plans DROP COLUMN validation_contract_set_hash"
                )
            )
            connection.execute(
                text("DROP TABLE execution_task_validation_specifications")
            )
            run_schema_migrations(engine, _migrations_through_29b3())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO execution_tasks "
                    "(execution_plan_id, plan_task_id, title, blocking_state, "
                    "task_spec, done_when, status) VALUES "
                    "(1, 'task-1', 'Task', 'blocking', '{}', '[]', 'pending')"
                )
            )
        run_schema_migrations(engine)
        run_schema_migrations(engine)
        columns = {
            column["name"] for column in inspect(engine).get_columns("execution_tasks")
        }
        assert "state_version" in columns
        assert inspect(engine).has_table("execution_task_transitions")
        with engine.connect() as connection:
            row = connection.execute(
                text("SELECT status, state_version FROM execution_tasks")
            ).one()
            event_count = connection.execute(
                text("SELECT COUNT(*) FROM execution_task_transitions")
            ).scalar_one()
        assert tuple(row) == ("pending", 0)
        assert event_count == 0
    finally:
        engine.dispose()


def test_migration_refuses_existing_non_pending_task(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'phase29b-invalid.db'}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE execution_task_transitions"))
            connection.execute(
                text("ALTER TABLE execution_tasks DROP COLUMN state_version")
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_tasks DROP COLUMN "
                    "validation_contract_status"
                )
            )
            connection.execute(
                text(
                    "DROP INDEX IF EXISTS " "ix_execution_tasks_validation_contract_id"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_tasks DROP COLUMN " "validation_contract_id"
                )
            )
            connection.execute(
                text(
                    "DROP INDEX IF EXISTS "
                    "ix_execution_plans_validation_contract_set_hash"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE execution_plans DROP COLUMN validation_contract_set_hash"
                )
            )
            connection.execute(
                text("DROP TABLE execution_task_validation_specifications")
            )
            run_schema_migrations(engine, _migrations_through_29b3())
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO execution_tasks "
                    "(execution_plan_id, plan_task_id, title, blocking_state, "
                    "task_spec, done_when, status) VALUES "
                    "(1, 'task-1', 'Task', 'blocking', '{}', '[]', 'running')"
                )
            )
        with pytest.raises(RuntimeError, match="non-pending"):
            run_schema_migrations(engine)
        with engine.connect() as connection:
            applied = connection.execute(
                text(
                    "SELECT COUNT(*) FROM schema_migrations "
                    "WHERE version = '033_execution_task_lifecycle'"
                )
            ).scalar_one()
        assert applied == 0
    finally:
        engine.dispose()


def test_fresh_create_all_schema_matches_lifecycle_migration_shape():
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        run_schema_migrations(engine)
        columns = {
            column["name"] for column in inspect(engine).get_columns("execution_tasks")
        }
        transition_columns = {
            column["name"]
            for column in inspect(engine).get_columns("execution_task_transitions")
        }
        assert "state_version" in columns
        assert transition_columns == {
            "id",
            "execution_plan_id",
            "execution_task_id",
            "plan_task_id",
            "sequence",
            "from_state",
            "to_state",
            "reason_code",
            "reason_detail",
            "actor_type",
            "actor_id",
            "command_id",
            "expected_version",
            "resulting_version",
            "canonical_command_hash",
            "canonical_payload_hash",
            "previous_event_hash",
            "event_hash",
            "runtime_attempt_id",
            "runtime_lease_id",
            "runtime_ownership_fence",
            "created_at",
        }
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
