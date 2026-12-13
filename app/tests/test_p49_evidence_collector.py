from __future__ import annotations

import argparse
import json
import stat
from pathlib import Path

from scripts.evals import collect_canonical_evidence as collector


def _args(tmp_path: Path, **overrides):
    tmp_path.mkdir(parents=True, exist_ok=True)
    events = tmp_path / "events"
    events.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    values = {
        "case_id": "synthetic-case",
        "repository_sha": "synthetic-sha",
        "project_id": 3,
        "task_id": 5,
        "session_id": 7,
        "task_execution_id": 9,
        "events_dir": str(events),
        "model_workspace": str(workspace),
        "output": str(tmp_path / "private-evidence"),
        "artifact": [],
        "log_entries": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_collector_selects_only_matching_session_task_and_private_bundle(tmp_path):
    args = _args(tmp_path)
    events = Path(args.events_dir)
    (events / "session_7_task_5.jsonl").write_text(
        json.dumps({"session_id": 7, "task_id": 5, "event_id": "keep"})
        + "\n"
        + json.dumps({"session_id": 70, "task_id": 50, "event_id": "exclude"})
        + "\n",
        encoding="utf-8",
    )
    (events / "session_7_task_5_state_snapshots.jsonl").write_text(
        json.dumps({"session_id": 7, "task_id": 5, "trigger": "step"}) + "\n",
        encoding="utf-8",
    )
    response = tmp_path / "response.json"
    response.write_text(
        json.dumps(
            {
                "schema_version": "planning_provider_response_evidence.v1",
                "identity": {
                    "project_id": 3,
                    "task_id": 5,
                    "session_id": 7,
                    "task_execution_id": 9,
                },
                "request": {
                    "wire_payload": {"retained": True, "truncated": False},
                    "serialized_request": {
                        "observed": True,
                        "matches_adapter_payload": True,
                    },
                },
                "capture_scope": "planning_generation",
                "planning_parse": {"status": "accepted"},
                "completeness": {"status": "complete", "limitations": []},
                "evidence_persistence": {"status": "complete", "errors": []},
            }
        ),
        encoding="utf-8",
    )
    args.artifact = [str(response)]
    args.log_entries = _log_entries(tmp_path, requests=0)

    result = collector.collect(args)
    bundle = Path(args.output)

    assert result["bundle_complete"] is True
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o700
    assert stat.S_IMODE((bundle / "manifest.json").stat().st_mode) == 0o600
    events_text = (bundle / "events.jsonl").read_text(encoding="utf-8")
    assert '"event_id": "keep"' in events_text
    assert "exclude" not in events_text
    assert (bundle / "state_snapshots.jsonl").exists()
    assert (bundle / "selected" / "artifact-00-response.json").exists()


def test_collector_marks_missing_and_cap_limited_evidence_incomplete(
    tmp_path, monkeypatch
):
    args = _args(tmp_path)
    events = Path(args.events_dir)
    (events / "session_7_task_5.jsonl").write_text("x" * 32, encoding="utf-8")
    (events / "session_7_task_5_state_snapshots.jsonl").write_text(
        "y" * 32, encoding="utf-8"
    )
    monkeypatch.setattr(collector, "MAX_BUNDLE_BYTES", 16)

    result = collector.collect(args)

    assert result["bundle_complete"] is False
    assert any(
        item["status"] in {"storage_cap_exceeded", "source_scan_cap_exceeded"}
        for item in result["artifacts"]
    )
    assert "cap" in " ".join(result["limitations"])


def test_collector_refuses_model_workspace_and_overwrite(tmp_path):
    args = _args(tmp_path, output=str(tmp_path / "workspace" / "evidence"))
    try:
        collector.collect(args)
    except ValueError as exc:
        assert "outside the model workspace" in str(exc)
    else:
        raise AssertionError("workspace-local evidence must be rejected")


def _provider_artifact(path: Path, *, scope: str, call_id: str, stage=None) -> str:
    path.write_text(
        json.dumps(
            {
                "schema_version": f"{scope}_provider_response_evidence.v1",
                "capture_scope": scope,
                "correlation": {"provider_call_id": call_id},
                "identity": {
                    "project_id": 3,
                    "task_id": 5,
                    "session_id": 7,
                    "task_execution_id": 9,
                    "stage": stage,
                },
                "request": {
                    "wire_payload": {"retained": True, "truncated": False},
                    "serialized_request": {
                        "observed": True,
                        "matches_adapter_payload": True,
                    },
                },
                "planning_parse": {"status": "accepted"},
                "debug_repair": {"decision": "rejected"},
                "stage_outcomes": {"target_selection_parse": {"status": "accepted"}},
                "completeness": {"status": "complete", "limitations": []},
                "evidence_persistence": {"status": "complete", "errors": []},
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def _reached_journal(args) -> None:
    rows = [
        {"event_type": "phase_started", "details": {"phase": "planning"}},
        {"event_type": "validation_result", "details": {"stage": "plan"}},
        {"event_type": "planning_repair_arbitration", "details": {}},
        {
            "event_type": "repair_rejected",
            "details": {"debug_repair_request_ids": ["dbg-1"]},
        },
    ]
    Path(args.events_dir, "session_7_task_5.jsonl").write_text(
        "".join(
            json.dumps({"session_id": 7, "task_id": 5, **row}) + "\n" for row in rows
        ),
        encoding="utf-8",
    )
    Path(args.events_dir, "session_7_task_5_state_snapshots.jsonl").write_text(
        json.dumps({"session_id": 7, "task_id": 5}) + "\n", encoding="utf-8"
    )


def test_collector_omitted_reached_provider_artifact_is_not_causally_complete(
    tmp_path,
):
    args = _args(tmp_path, log_entries=_log_entries(tmp_path, requests=0))
    _reached_journal(args)
    # Planning generation and Debug Repair are supplied; the reached Planning
    # Repair artifact is deliberately omitted.
    args.artifact = [
        _provider_artifact(
            tmp_path / "planning.json", scope="planning_generation", call_id="p-1"
        ),
        _provider_artifact(
            tmp_path / "debug.json",
            scope="debug_repair",
            call_id="debug-repair-dbg-1",
        ),
    ]

    result = collector.collect(args)

    assert result["bundle_complete"] is False
    stages = result["inference_reconciliation"]["stages"]
    assert stages["planning"]["status"] == "reached_without_evidence"
    assert stages["planning"]["reached_lower_bound"] == 2
    assert stages["planning"]["supplied"] == 1
    assert stages["debug_repair"]["status"] == "evidenced"
    assert stages["plan_target_selection"]["status"] == "not_reached"
    assert stages["completion_repair"]["status"] == "not_reached"
    assert any("planning" in item for item in result["limitations"])


def test_collector_missing_debug_request_artifact_names_the_reached_request(
    tmp_path,
):
    args = _args(tmp_path)
    _reached_journal(args)
    args.artifact = [
        _provider_artifact(
            tmp_path / f"planning-{index}.json",
            scope=scope,
            call_id=f"p-{index}",
        )
        for index, scope in enumerate(("planning_generation", "planning_repair"))
    ]

    result = collector.collect(args)

    debug = result["inference_reconciliation"]["stages"]["debug_repair"]
    assert result["bundle_complete"] is False
    assert debug["status"] == "reached_without_evidence"
    assert debug["missing_request_ids"] == ["dbg-1"]


def test_collector_all_reached_artifacts_supplied_is_complete(tmp_path):
    args = _args(tmp_path, log_entries=_log_entries(tmp_path, requests=0))
    _reached_journal(args)
    args.artifact = [
        _provider_artifact(
            tmp_path / "planning.json", scope="planning_generation", call_id="p-1"
        ),
        _provider_artifact(
            tmp_path / "repair.json", scope="planning_repair", call_id="p-2"
        ),
        _provider_artifact(
            tmp_path / "debug.json",
            scope="debug_repair",
            call_id="debug-repair-dbg-1",
        ),
    ]

    result = collector.collect(args)

    assert result["limitations"] == []
    assert result["bundle_complete"] is True
    stages = result["inference_reconciliation"]["stages"]
    assert stages["planning"]["status"] == "evidenced"
    assert stages["debug_repair"]["status"] == "evidenced"


def _log_entries(tmp_path: Path, requests: int) -> str:
    path = tmp_path / "log-entries.json"
    rows = [
        {
            "session_id": 7,
            "task_id": 5,
            "log_metadata": json.dumps(
                {"stage": "plan_target_selection", "requests": requests}
            ),
        },
        {
            "session_id": 70,
            "task_id": 5,
            "log_metadata": json.dumps(
                {"stage": "plan_target_selection", "requests": 4}
            ),
        },
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return str(path)


def _complete_planning_and_debug(tmp_path: Path) -> list[str]:
    return [
        _provider_artifact(
            tmp_path / "planning.json", scope="planning_generation", call_id="p-1"
        ),
        _provider_artifact(
            tmp_path / "repair.json", scope="planning_repair", call_id="p-2"
        ),
        _provider_artifact(
            tmp_path / "debug.json",
            scope="debug_repair",
            call_id="debug-repair-dbg-1",
        ),
    ]


def test_collector_target_selection_reach_requires_log_entries(tmp_path):
    args = _args(tmp_path)
    _reached_journal(args)
    args.artifact = _complete_planning_and_debug(tmp_path)

    result = collector.collect(args)

    selection = result["inference_reconciliation"]["stages"]["plan_target_selection"]
    assert selection["status"] == "reach_unobservable"
    assert result["bundle_complete"] is False


def test_collector_omitted_target_selection_artifact_is_detected(tmp_path):
    args = _args(tmp_path, log_entries=_log_entries(tmp_path, requests=1))
    _reached_journal(args)
    args.artifact = _complete_planning_and_debug(tmp_path)

    result = collector.collect(args)

    selection = result["inference_reconciliation"]["stages"]["plan_target_selection"]
    assert selection["reached_lower_bound"] == 1
    assert selection["status"] == "reached_without_evidence"
    assert result["bundle_complete"] is False

    args = _args(tmp_path / "second", log_entries=_log_entries(tmp_path, requests=1))
    _reached_journal(args)
    args.artifact = _complete_planning_and_debug(tmp_path) + [
        _provider_artifact(
            tmp_path / "selection.json",
            scope="planning_generation",
            call_id="p-3",
            stage="plan_target_selection",
        )
    ]
    result = collector.collect(args)
    assert result["limitations"] == []
    assert result["bundle_complete"] is True
