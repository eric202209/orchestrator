"""Focused Phase 29C-10 immutable schema and JSON Schema boundary tests."""

from __future__ import annotations


import pytest
from sqlalchemy import create_engine, inspect, text

from app.db_migrations import run_schema_migrations
from app.models import Base
from app.services.execution.validation_schema import (
    CreateValidationSchemaCommand,
    ExecutionValidationSchemaService,
    MAX_SCHEMA_ENCODED_BYTES,
    SUPPORTED_SCHEMA_DIALECT,
    ValidationSchemaError,
    canonicalize_validation_schema,
)


def test_schema_is_canonical_content_identity_and_replay_safe(db_session):
    service = ExecutionValidationSchemaService(db_session)
    first = service.create(
        CreateValidationSchemaCommand(
            schema={"$schema": SUPPORTED_SCHEMA_DIALECT, "type": "object"},
            idempotency_key="schema-create-1",
        )
    )
    equivalent = service.create(
        CreateValidationSchemaCommand(
            schema={"type": "object", "$schema": SUPPORTED_SCHEMA_DIALECT},
            idempotency_key="schema-create-1",
        )
    )
    assert equivalent.replayed
    assert first.schema.schema_id.startswith("sha256:")
    assert first.schema.schema_id == first.schema.schema_sha256
    assert service.verify_integrity(first.schema.id).verified

    with pytest.raises(ValidationSchemaError) as conflict:
        service.create(
            CreateValidationSchemaCommand(
                schema={"$schema": SUPPORTED_SCHEMA_DIALECT, "type": "array"},
                idempotency_key="schema-create-1",
            )
        )
    assert conflict.value.code == "validation_schema_idempotency_conflict"


@pytest.mark.parametrize(
    "schema,code",
    [
        (
            {"$schema": SUPPORTED_SCHEMA_DIALECT, "$ref": "https://example.invalid/x"},
            "validation_schema_external_reference",
        ),
        (
            {"$schema": SUPPORTED_SCHEMA_DIALECT, "format": "email"},
            "validation_schema_keyword_unsupported",
        ),
    ],
)
def test_schema_safety_rejects_external_references_and_unsupported_keywords(
    schema, code
):
    with pytest.raises(ValidationSchemaError) as exc_info:
        canonicalize_validation_schema(schema)
    assert exc_info.value.code == code


def test_schema_size_bound_is_enforced():
    with pytest.raises(ValidationSchemaError) as exc_info:
        canonicalize_validation_schema(
            {
                "$schema": SUPPORTED_SCHEMA_DIALECT,
                "description": "x" * MAX_SCHEMA_ENCODED_BYTES,
            }
        )
    assert exc_info.value.code == "validation_schema_bound_exceeded"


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
