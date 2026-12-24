"""Focused Phase 29C-12 execution-evidence validation boundary tests."""

from __future__ import annotations


import pytest
from sqlalchemy import create_engine, inspect

from app.models import Base
from app.db_migrations import MIGRATIONS, run_schema_migrations
from app.services.planning.validation_contract import (
    StructuredValidationContract,
    ValidationContractError,
    ValidationEvidenceDescriptor,
    VALIDATION_CONTRACT_SCHEMA_VERSION,
    VALIDATION_ENVIRONMENT_SCHEMA_VERSION,
)

from test_phase29c7a_validation_contract import _pass_policy

ENVIRONMENT_HASH = "a" * 64


# ---------------------------------------------------------------------------
# Contract binding, hashing, and historical compatibility
# ---------------------------------------------------------------------------


def test_descriptor_requires_matching_producer_for_kind():
    with pytest.raises(ValidationContractError) as excinfo:
        ValidationEvidenceDescriptor(
            evidence_key="exec_evidence",
            evidence_type="execution_evidence",
            source="execution_evidence",
            expected_evidence_kind="test",
            expected_producer="runtime",
        )
    assert excinfo.value.code == "validation_evidence_descriptor_invalid"


def test_descriptor_forbids_kind_binding_outside_execution_evidence_source():
    with pytest.raises(ValidationContractError):
        ValidationEvidenceDescriptor(
            evidence_key="primary_output",
            evidence_type="candidate_output_reference",
            source="candidate_outcome",
            expected_evidence_kind="test",
            expected_producer="test-runner",
        )


def test_execution_evidence_predicate_requires_execution_evidence_descriptor():
    with pytest.raises(ValidationContractError):
        StructuredValidationContract.from_mapping(
            {
                "schema_version": VALIDATION_CONTRACT_SCHEMA_VERSION,
                "status": "structured_executable",
                "predicates": [
                    {
                        "predicate_id": "execution_evidence_exists",
                        "predicate_version": 1,
                        "evidence_key": "primary_output",
                        "parameters": {},
                        "required": True,
                        "order": 10,
                    }
                ],
                "evidence_descriptors": [
                    {
                        "evidence_key": "primary_output",
                        "evidence_type": "candidate_output_reference",
                        "source": "candidate_outcome",
                        "required": True,
                        "expected_media_type": None,
                        "expected_hash_algorithm": None,
                        "resolver_version": "candidate-evidence-resolver/1",
                    }
                ],
                "pass_policy": _pass_policy(),
                "review_requirement": {
                    "requirement": "none",
                    "requirement_version": 1,
                },
                "environment": {
                    "schema_version": VALIDATION_ENVIRONMENT_SCHEMA_VERSION,
                    "validator_set_id": "deterministic_readonly",
                    "validator_set_version": "1",
                    "configuration_hash": ENVIRONMENT_HASH,
                    "resolver_version": "candidate-evidence-resolver/1",
                    "toolchain_identity": "test-toolchain",
                    "timezone": "UTC",
                    "locale": "C",
                },
                "specification_source": "authored",
            }
        )


def test_historical_descriptor_payload_without_new_fields_still_parses():
    legacy_payload = {
        "evidence_key": "primary_output",
        "evidence_type": "candidate_output_reference",
        "source": "candidate_outcome",
        "required": True,
        "expected_media_type": None,
        "expected_hash_algorithm": None,
        "resolver_version": "candidate-evidence-resolver/1",
    }
    descriptor = ValidationEvidenceDescriptor.from_mapping(legacy_payload)
    assert descriptor.expected_evidence_kind is None
    assert descriptor.expected_producer is None


# ---------------------------------------------------------------------------
# Resolution and predicate classification
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Migration replay
# ---------------------------------------------------------------------------


def test_migration_045_is_additive_and_replay_safe():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    run_schema_migrations(engine, MIGRATIONS)
    run_schema_migrations(engine, MIGRATIONS)  # replay must be a no-op
    inspector = inspect(engine)
    index_names = {
        row["name"]
        for row in inspector.get_indexes("execution_task_resolved_validation_evidence")
    }
    assert "ix_execution_task_resolved_evidence_source_key" in index_names
    # C9/C10/C11 tables remain untouched by this migration.
    for table in (
        "execution_task_candidate_contents",
        "execution_validation_schemas",
        "execution_evidence",
    ):
        assert table in inspector.get_table_names()
