"""A registered planner contract, as a retry request can supply it."""

from typing import Any


def registered_planner_contract_payload() -> dict[str, Any]:
    source_paths = ["app/main.py"]
    test_paths = ["tests/test_certification.py"]
    return {
        "contract_id": "ST23-PLANNER-001",
        "contract_version": "v1",
        "scenario_id": "S1-2",
        "source_expectation": "SOURCE_PRESENT",
        "test_expectation": "EXPECTED_TEST_PRESENT",
        "structural_evidence": [
            "CONTRACT_REGISTERED",
            "SCENARIO_ID_MATCH",
            "SOURCE_EXPECTATION_DECLARED",
            "TEST_EXPECTATION_DECLARED",
        ],
        "source_paths": source_paths,
        "test_paths": test_paths,
        "registered_scenario_contract": {
            "specification_version": "phase31-stage1-scenario/1",
            "scenario_id": "S1-2",
            "source_expectation": "SOURCE_PRESENT",
            "test_expectation": "EXPECTED_TEST_PRESENT",
            "source_inventory": source_paths,
            "test_inventory": test_paths,
        },
        "source_expectations": {
            "registered": "SOURCE_PRESENT",
            "scenario": "SOURCE_PRESENT",
        },
        "test_expectations": {
            "registered": "EXPECTED_TEST_PRESENT",
            "scenario": "EXPECTED_TEST_PRESENT",
        },
        "required_source_inventory": source_paths,
        "required_test_inventory": test_paths,
    }
