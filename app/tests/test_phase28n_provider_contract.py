from dataclasses import fields

from app.services.planning.planning_brief_stage_support import (
    PLANNING_BRIEF_CANDIDATE_FIELDS,
    PLANNING_BRIEF_CANDIDATE_RECORD_TYPES,
    parse_planning_brief_candidate,
)
from app.services.planning.provider_contract import (
    TASK_PLAN_GROUPED_REPRESENTATION_POLICY,
    TASK_PLAN_MINIMAL_REPRESENTATION_POLICY,
    build_planning_brief_schema_contract,
    build_structured_task_plan_schema_contract,
)
from app.services.planning.structured_task_plan import (
    Dependency,
    EffortEstimate,
    ExecutionGroup,
    ExecutionProfile,
    IntentionalOmission,
    Task,
    Traceability,
    WorkItem,
)
from app.services.planning.structured_task_plan_stage_support import (
    STRUCTURED_TASK_PLAN_CANDIDATE_FIELDS,
    parse_structured_task_plan_candidate,
)


def _assert_record_coverage(contract, record_type):
    record = contract.get("record", contract)
    domain_fields = {item.name for item in fields(record_type)} - {"id"}
    described_fields = set(record["fields"])
    assert described_fields == domain_fields
    assert (
        set(record["required_fields"]) | set(record["optional_fields"]) == domain_fields
    )
    assert "id" in record["forbidden_fields"]


def test_planning_brief_contract_covers_every_parser_record_field():
    contract = build_planning_brief_schema_contract()
    top_level = contract["top_level"]
    assert top_level["required_fields"] == list(PLANNING_BRIEF_CANDIDATE_FIELDS)
    assert set(top_level["fields"]) == set(PLANNING_BRIEF_CANDIDATE_FIELDS)
    for collection, record_type in PLANNING_BRIEF_CANDIDATE_RECORD_TYPES.items():
        _assert_record_coverage(top_level["fields"][collection], record_type)

    acceptance = top_level["fields"]["acceptance_criteria"]["record"]["fields"]
    assumption = top_level["fields"]["assumptions"]["record"]["fields"]
    interface = top_level["fields"]["interface_contracts"]["record"]["fields"]
    assert "verification_method" in acceptance
    assert "impact_if_false" in assumption
    assert "change_permission" in interface
    assert set(contract["forbidden_legacy_fields"]) >= {
        "title",
        "description",
        "objectives",
        "deliverables",
        "timeline",
    }


def test_structured_task_plan_contract_covers_all_nested_parser_records():
    contract = build_structured_task_plan_schema_contract()
    assert contract["top_level"]["required_fields"] == list(
        STRUCTURED_TASK_PLAN_CANDIDATE_FIELDS
    )
    record_types = {
        "Task": Task,
        "Dependency": Dependency,
        "ExecutionGroup": ExecutionGroup,
        "IntentionalOmission": IntentionalOmission,
        "WorkItem": WorkItem,
        "Traceability": Traceability,
        "EffortEstimate": EffortEstimate,
        "ExecutionProfile": ExecutionProfile,
    }
    for name, record_type in record_types.items():
        _assert_record_coverage(contract["additional_record_types"][name], record_type)
    assert "TASK-NNN" in contract["forbidden_fields"]
    assert "topology" in contract["application_owned_fields"]
    assert "cycle" in contract["graph_constraints"]["dependencies"]


def test_structured_task_plan_contract_states_coverage_and_group_authority():
    contract = build_structured_task_plan_schema_contract()

    coverage = contract["semantic_rules"]["coverage"]
    assert set(coverage["required_target_kinds"]) == {
        "goal",
        "requirement",
        "acceptance_criterion",
        "constraint",
    }
    assert "Silence is not coverage" in coverage["accounting"]
    assert "narrative" in coverage["accounting"]
    assert coverage["traceability_roles"]["constraint"] == ["constrained_by"]
    assert set(coverage["omission_target_kinds"]) == {
        "requirement",
        "acceptance_criterion",
    }
    assert "required" in coverage["omission_restriction"].lower()

    groups = contract["semantic_rules"]["execution_groups"]
    assert groups["optional"] is True
    assert "execution_groups: []" in groups["representation_policy"]
    assert "artifact_ready" in groups["grouped_representation_policy"]
    assert groups["representation_policy"] == TASK_PLAN_MINIMAL_REPRESENTATION_POLICY
    assert (
        groups["grouped_representation_policy"]
        == TASK_PLAN_GROUPED_REPRESENTATION_POLICY
    )
    assert "sequential" in groups["sequential_member_rule"]
    assert "cross-group" in groups["cross_group_dependencies"].lower()


def test_strict_parsers_still_reject_legacy_and_application_owned_fields():
    try:
        parse_planning_brief_candidate({"title": "legacy"})
    except Exception as exc:
        assert "unknown fields" in str(exc)
    else:
        raise AssertionError("legacy Planning Brief shape was accepted")

    try:
        parse_structured_task_plan_candidate(
            {
                "tasks": [],
                "dependencies": [],
                "execution_groups": [],
                "intentional_omissions": [],
                "topology": {},
            }
        )
    except Exception as exc:
        assert "unknown" in str(exc)
    else:
        raise AssertionError("application-owned Task Plan field was accepted")
