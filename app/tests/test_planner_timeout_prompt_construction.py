import json


from app.services.orchestration.planning.repair_evidence import (
    record_pending_planning_repair_triplet,
    write_failed_planning_repair_triplet,
)


def test_failed_planning_repair_triplet_evidence_is_redacted(tmp_path):
    previous_plan = [
        {
            "step_number": 1,
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/small_cli/cli.py",
                    "content": "def main(): return 0",
                }
            ],
        }
    ]
    repaired_plan = [
        {
            "step_number": 1,
            "commands": ["python -m pytest"],
            "ops": [],
        }
    ]

    record_pending_planning_repair_triplet(
        project_dir=tmp_path,
        session_id=11,
        task_id=22,
        evidence_seq=1,
        previous_plan_text=json.dumps(previous_plan),
        repair_prompt=(
            "Repair this plan. OPENAI_API_KEY=sk-testsecret1234567890 "
            "Authorization: Bearer abc.def"
        ),
        repaired_plan_text=json.dumps(repaired_plan),
        metadata={"api_key": "sk-anothersecret123456"},
    )

    artifact_ref = write_failed_planning_repair_triplet(
        project_dir=tmp_path,
        control_state_location=tmp_path,
        session_id=11,
        task_id=22,
        evidence_seq=1,
        repair_attempt=1,
        previous_plan=previous_plan,
        repaired_plan=repaired_plan,
        repaired_output_text=json.dumps(repaired_plan),
        arbitration={
            "outcome": "regressed",
            "arbitration_action": "reject_materialization_regression",
            "regression_labels": ["removed_materialization"],
        },
    )

    assert artifact_ref is not None
    artifact_path = (
        tmp_path
        / ".agent"
        / "planning-repair-evidence"
        / ("session_11_task_22_repair_attempt_1_failed.json")
    )
    assert artifact_ref["artifact_path"] == str(artifact_path)
    payload = json.loads(artifact_path.read_text())
    serialized = json.dumps(payload)

    assert payload["artifact_type"] == "planning_repair_failed_arbitration_triplet"
    assert payload["previous_plan"][0]["ops"][0]["path"] == "src/small_cli/cli.py"
    assert payload["repaired_plan"][0]["ops"] == []
    assert "repair_prompt" in payload
    assert "sk-testsecret1234567890" not in serialized
    assert "sk-anothersecret123456" not in serialized
    assert "abc.def" not in serialized
    assert "<redacted>" in serialized
