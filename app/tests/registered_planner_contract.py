"""A registered planner contract, as a retry request can supply it."""

from typing import Any


def registered_planner_contract_payload() -> dict[str, Any]:
    def bound(contract_id: str, expectation: str, fact: str) -> dict[str, Any]:
        return {
            "contract_id": contract_id,
            "contract_version": "v1",
            "scenario_id": "S1-2",
            "expectation": expectation,
            "structural_evidence": ["CONTRACT_REGISTERED", "SCENARIO_ID_MATCH", fact],
        }

    review = bound("ST23-REVIEW-001", "REVIEW_NOT_REQUIRED", "REVIEW_DECISION_RECORDED")
    publication = bound(
        "ST23-PUBLICATION-001", "PUBLICATION_REQUIRED", "PUBLICATION_FACT_RECORDED"
    )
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
        "contract_source": "phase31_certification_runner",
        "registered_scenario_contract": {
            "specification_version": "phase31-stage1-scenario/1",
            "scenario_id": "S1-2",
            "source_expectation": "SOURCE_PRESENT",
            "test_expectation": "EXPECTED_TEST_PRESENT",
            "source_inventory": source_paths,
            "test_inventory": test_paths,
            "review_contract": review,
            "publication_contract": publication,
        },
        "review_contract": review,
        "publication_contract": publication,
        "source_expectations": {
            "registered": "SOURCE_PRESENT",
            "scenario": "SOURCE_PRESENT",
        },
        "test_expectations": {
            "registered": "EXPECTED_TEST_PRESENT",
            "scenario": "EXPECTED_TEST_PRESENT",
        },
        "review_expectation": "REVIEW_NOT_REQUIRED",
        "publication_expectation": "PUBLICATION_REQUIRED",
        "required_source_inventory": source_paths,
        "required_test_inventory": test_paths,
    }
