from __future__ import annotations

import argparse
import json
import stat
from pathlib import Path

from scripts.evals import collect_canonical_evidence as collector


def _args(tmp_path: Path, **overrides):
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
