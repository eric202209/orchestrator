"""Phase 29C-7A Planning validation contract, its approval, and migration 038."""

from __future__ import annotations

from dataclasses import replace
import json
import uuid

import pytest
from sqlalchemy import create_engine, inspect

from app.db_migrations import _migration_038_execution_task_validation_contract
from app.models import Base, PlanningCheckpoint, PlanningSession, Project
from app.services.planning.input_manifest import build_input_manifest
from app.services.planning.operator_review import ReviewActor
from app.services.planning.operator_review_persistence import OperatorReviewService
from app.services.planning.planning_brief import (
    AcceptanceCriterion,
    Constraint,
    Goal,
    ImplementationStrategy,
    PlanningBrief,
    Requirement,
    ScopeItem,
    SourceReference,
    ValidationStrategy,
    validate_planning_brief,
)
from app.services.planning.protocol_persistence import (
    PlanningProtocolPersistenceService,
)
from app.services.planning.structured_task_plan import (
    BriefReference,
    Dependency,
    EffortEstimate,
    ExecutionGroup as PlanExecutionGroup,
    ExecutionProfile,
    InputManifestReference,
    StructuredTaskPlan,
    Task,
    Traceability,
    WorkItem,
    validate_structured_task_plan,
)
from app.services.planning.validation_contract import (
    StructuredValidationContract,
    ValidationContractError,
    ValidationEnvironmentIdentity,
    ValidationPredicate,
    VALIDATION_CONTRACT_SCHEMA_VERSION,
    VALIDATION_ENVIRONMENT_SCHEMA_VERSION,
    build_task_validation_contract,
    canonical_validation_hash,
)


def _manifest(session_id: int, generation: str):
    return build_input_manifest(
        session_id=session_id,
        session_generation_id=generation,
        planning_request={"message_id": 42, "content": "Implement the Task Plan."},
        clarification_messages=[],
        project_metadata={
            "project_id": 9,
            "name": "Execution Plan project",
            "description": "Bounded",
        },
        project_rules="Preserve compatibility.",
        repository={
            "available": False,
            "identity": None,
            "workspace": "/workspace",
            "revision": None,
            "dirty": None,
        },
        runtime_configuration={
            "provider": "local",
            "backend": "test",
            "model": "test-model",
        },
        stage_configuration={
            "stages": [{"identifier": "planning_brief", "version": 1}]
        },
        selection_timestamps={"engineering_context": "2026-07-20T00:00:00+00:00"},
        manifest_built_at="2026-07-20T00:00:00+00:00",
    )


def _brief(manifest):
    source = manifest.sources[0]
    source_ref = SourceReference(
        source.source_id, source.source_type, source.content_hash
    )
    return PlanningBrief.create(
        input_manifest=manifest,
        objective=Goal(
            "provider-goal", "Implement the canonical Task Plan.", (source.source_id,)
        ),
        scope=(
            ScopeItem(
                "provider-scope",
                "in_scope",
                "Task Plan domain only.",
                (source.source_id,),
            ),
        ),
        requirements=(
            Requirement(
                "provider-req",
                "functional",
                "Implement the immutable Task Plan.",
                "required",
                (source.source_id,),
            ),
        ),
        constraints=(
            Constraint(
                "provider-con",
                "phase_do_not_change",
                "Do not call providers.",
                "must",
                "deterministic",
                (source.source_id,),
            ),
        ),
        acceptance_criteria=(
            AcceptanceCriterion(
                "provider-ac",
                "The Task Plan round-trips canonically.",
                "Run the domain tests.",
                ("REQ-001",),
                "required",
            ),
        ),
        implementation_strategy=(
            ImplementationStrategy(
                "provider-strategy",
                "Use immutable domain records.",
                (source.source_id,),
                ("REQ-001",),
                ("CON-001",),
            ),
        ),
        validation_strategy=(
            ValidationStrategy(
                "provider-validation",
                "Run deterministic validation.",
                (source.source_id,),
                ("AC-001",),
                ("REQ-001",),
            ),
        ),
        source_references=(source_ref,),
    )


def _task(candidate_id, title, category, references, *, expected=20):
    return Task(
        id=candidate_id,
        title=title,
        objective=title + " outcome",
        implementation_description="Perform the bounded canonical work.",
        rationale="The accepted Brief authorizes this atomic outcome.",
        priority="required",
        complexity="small",
        estimated_effort=EffortEstimate(
            unit="person_minutes",
            lower=expected // 2,
            expected=expected,
            upper=expected * 2,
            confidence="medium",
        ),
        category=category,
        execution_profile=ExecutionProfile(
            "agent", "isolated_workspace", "project", "none", "safe", "after_task"
        ),
        blocking_state="blocking",
        work_items=(
            WorkItem(
                "implement",
                "app/task_plan.py",
                "canonical result",
                "focused tests pass",
            ),
        ),
        traceability=references,
    )


def _plan(*, manifest_id="manifest"):
    implementation = _task(
        "implementation-candidate",
        "Implement Task Plan",
        "implementation",
        (
            Traceability("goal", "GOAL-001", "implements"),
            Traceability("requirement", "REQ-001", "implements"),
            Traceability("constraint", "CON-001", "constrained_by"),
        ),
    )
    verification = _task(
        "verification-candidate",
        "Verify Task Plan",
        "verification",
        (Traceability("acceptance_criterion", "AC-001", "verifies"),),
        expected=10,
    )
    return StructuredTaskPlan.create(
        brief_ref=BriefReference("7", "c" * 64),
        input_manifest_ref=InputManifestReference(manifest_id, "d" * 64),
        tasks=(implementation, verification),
        dependencies=(
            Dependency(
                "candidate-dependency",
                "implementation-candidate",
                "verification-candidate",
                "hard_completion",
                "implementation artifact is required",
            ),
        ),
        execution_groups=(
            PlanExecutionGroup(
                id="",
                kind="sequential",
                order=1,
                task_ids=("implementation-candidate", "verification-candidate"),
                parallel_limit=1,
                skip_policy="not_skippable",
            ),
        ),
    )


def _seed_session(db_session):
    project = Project(
        name=f"Execution Plan {uuid.uuid4().hex[:8]}",
        workspace_path=f"execution-plan-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(project)
    db_session.flush()
    session = PlanningSession(
        project_id=project.id,
        title="Execution Plan commit",
        prompt="Implement the canonical Task Plan.",
        status="active",
        protocol_version="v2",
        generation_id=str(uuid.uuid4()),
        processing_token="execution-plan-fence",
    )
    db_session.add(session)
    db_session.commit()
    db_session.refresh(session)
    return project, session


def _environment() -> dict[str, str]:
    return {
        "schema_version": VALIDATION_ENVIRONMENT_SCHEMA_VERSION,
        "validator_set_id": "deterministic_readonly",
        "validator_set_version": "1",
        "configuration_hash": "a" * 64,
        "resolver_version": "candidate-evidence-resolver/1",
        "toolchain_identity": "test-toolchain",
        "timezone": "UTC",
        "locale": "C",
    }


def _pass_policy() -> dict[str, object]:
    return {
        "policy_id": "all_required",
        "policy_version": 1,
        "optional_predicate_behavior": "ignore",
        "missing_evidence": "fail",
        "validator_error": "fail",
        "short_circuit": False,
        "review_separate_requirement": True,
    }


def _contract(
    *, predicate_id: str = "output_reference_exists"
) -> StructuredValidationContract:
    return StructuredValidationContract.from_mapping(
        {
            "schema_version": VALIDATION_CONTRACT_SCHEMA_VERSION,
            "status": "structured_executable",
            "predicates": [
                {
                    "predicate_id": predicate_id,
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
                    "expected_media_type": "application/json",
                    "expected_hash_algorithm": None,
                    "resolver_version": "candidate-evidence-resolver/1",
                }
            ],
            "pass_policy": _pass_policy(),
            "review_requirement": {
                "requirement": "none",
                "requirement_version": 1,
            },
            "environment": _environment(),
            "specification_source": "authored",
        }
    )


def test_supported_contract_is_bounded_and_canonical():
    contract = _contract()
    assert contract.predicates[0].predicate_id == "output_reference_exists"
    assert contract.environment.validator_set_id == "deterministic_readonly"
    assert canonical_validation_hash(contract.to_dict()) == canonical_validation_hash(
        StructuredValidationContract.from_mapping(contract.to_dict()).to_dict()
    )


@pytest.mark.parametrize(
    "predicate_id",
    ["python", "shell", "raw_llm_judgment", "arbitrary_sql"],
)
def test_unbounded_predicates_are_rejected(predicate_id):
    with pytest.raises(ValidationContractError) as exc_info:
        _contract(predicate_id=predicate_id)
    assert exc_info.value.code == "validation_predicate_unsupported"


def test_predicate_version_and_parameters_are_bounded():
    with pytest.raises(ValidationContractError) as exc_info:
        ValidationPredicate(
            "output_reference_exists",
            predicate_version=2,
            evidence_key="primary_output",
            parameters={},
            required=True,
            order=10,
        )
    assert exc_info.value.code == "validation_predicate_version_unsupported"

    with pytest.raises(ValidationContractError) as exc_info:
        ValidationPredicate(
            "required_fields_present",
            evidence_key="primary_output",
            parameters={"fields": ["ok"], "path": "/tmp/unbounded"},
            required=True,
            order=10,
        )
    assert exc_info.value.code == "validation_contract_parameters_invalid"


def test_pass_policy_review_and_environment_are_load_bearing_hash_inputs():
    contract = _contract()
    baseline = canonical_validation_hash(contract.to_dict())
    for changed in (
        replace(contract, review_requirement="operator_required"),
        replace(
            contract,
            environment=ValidationEnvironmentIdentity(configuration_hash="b" * 64),
        ),
    ):
        assert canonical_validation_hash(changed.to_dict()) != baseline

    altered_policy = dict(_pass_policy())
    altered_policy["policy_id"] = "all_predicates"
    with pytest.raises(ValidationContractError):
        StructuredValidationContract.from_mapping(
            {**contract.to_dict(), "pass_policy": altered_policy}
        )


def test_done_when_alone_is_legacy_and_is_not_parsed():
    item = WorkItem("implement", "app/output.json", "output", "the output is correct")
    assert "validation_contract" not in item.to_dict()
    projection = build_task_validation_contract(
        type("T", (), {"work_items": (item,)})()
    )
    assert projection.contract_status == "legacy_unstructured"
    assert projection.structured_contract is None
    assert projection.original_done_when == ("the output is correct",)


def test_structured_contract_is_explicitly_projected():
    item = WorkItem(
        "implement",
        "app/output.json",
        "output",
        "the output is present",
        validation_contract=_contract(),
    )
    projection = build_task_validation_contract(
        type("T", (), {"work_items": (item,)})()
    )
    assert projection.contract_status == "structured_executable"
    assert projection.canonical_payload["original_done_when"] == [
        "the output is present"
    ]
    assert projection.canonical_payload["structured_contract"] is not None


def test_structured_work_item_contract_is_kept_by_approval(db_session):
    _project, session = _seed_session(db_session)
    persistence = PlanningProtocolPersistenceService(db_session)
    manifest = _manifest(session.id, session.generation_id)
    persistence.record_input_manifest(session.id, manifest=manifest)
    brief = _brief(manifest)
    brief_checkpoint = persistence.record_planning_brief(
        session.id,
        brief=brief,
        acceptance=validate_planning_brief(brief, input_manifest=manifest),
        stage_generation_id="brief-stage",
        attempt_id="brief-attempt",
        fencing_token=session.processing_token,
        session_generation_id=session.generation_id,
    )
    candidate = _plan(manifest_id=manifest.manifest_id)
    candidate = replace(
        candidate,
        brief_ref=BriefReference(str(brief_checkpoint.id), brief.content_hash),
        input_manifest_ref=InputManifestReference(
            manifest.manifest_id, manifest.manifest_hash
        ),
        tasks=tuple(
            replace(
                task,
                work_items=tuple(
                    replace(item, validation_contract=_contract())
                    for item in task.work_items
                ),
            )
            for task in candidate.tasks
        ),
    )
    validation = validate_structured_task_plan(
        candidate, brief=brief, input_manifest=manifest
    )
    assert validation.protocol_acceptable, validation.errors
    checkpoint = persistence.record_structured_task_plan(
        session.id,
        task_plan=candidate,
        validation=validation,
        status="failed",
        stage_generation_id="task-plan-stage",
        attempt_id="task-plan-attempt",
        fencing_token=session.processing_token,
        session_generation_id=session.generation_id,
        parent_checkpoint_ids=(brief_checkpoint.id,),
        review_reason_codes=("explicit_operator_review",),
    )
    session.status = "failed"
    db_session.commit()
    review = OperatorReviewService(db_session).open_review_for_candidate(
        session.id, checkpoint.id
    )
    session.processing_token = None
    session.processing_started_at = None
    db_session.commit()
    approval = OperatorReviewService(db_session).approve_review_unchanged(
        review.review_id,
        ReviewActor("operator@example.test", "project_owner", "project_owner"),
        idempotency_key="structured-approval",
        comment="The authored structured validation contract is approved.",
    )
    db_session.commit()
    promotion = db_session.get(PlanningCheckpoint, approval.promotion.checkpoint_id)
    approved_tasks = json.loads(promotion.content)["tasks"]
    assert len(approved_tasks) == len(candidate.tasks)
    assert all(
        StructuredValidationContract.from_mapping(item["validation_contract"])
        == _contract()
        for task in approved_tasks
        for item in task["work_items"]
    )


def test_migration_classifies_existing_task_without_fabricating_predicates(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'validation-contract.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO execution_plans "
            "(project_id, planning_session_id, planning_commit_manifest_id, "
            "generation, protocol_version, source_commit_identity, "
            "source_plan_checkpoint_id, source_plan_hash, status) "
            "VALUES (1, 1, 1, 1, 'v2', 'commit-1', 1, :hash, 'active')",
            {"hash": "a" * 64},
        )
        connection.exec_driver_sql(
            "INSERT INTO execution_tasks "
            "(execution_plan_id, plan_task_id, title, blocking_state, task_spec, "
            "done_when, status, state_version, validation_contract_status) "
            "VALUES (1, 'TASK-001', 'Task', 'blocking', :spec, :done, 'pending', 0, "
            "'legacy_unstructured')",
            {"spec": "{}", "done": '["keep this text"]'},
        )
    _migration_038_execution_task_validation_contract(engine)
    _migration_038_execution_task_validation_contract(engine)
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT contract_status, structured_contract, original_done_when "
            "FROM execution_task_validation_specifications"
        ).one()
        assert row[0] == "legacy_unstructured"
        assert row[1] is None
        assert row[2] == '["keep this text"]'
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM execution_task_validation_specifications"
            ).scalar_one()
            == 1
        )
    columns = {item["name"] for item in inspect(engine).get_columns("execution_plans")}
    assert "validation_contract_set_hash" in columns
    engine.dispose()
