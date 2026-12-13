#!/usr/bin/env python3
"""Collect one explicitly identified canonical evaluation evidence bundle.

The collector reads only the event journal and state snapshot for the supplied
session/task plus explicitly named artifacts. It never enumerates project or
control-state directories. The default bundle cap is 10 MiB; omissions and
identity gaps are recorded in the manifest as incomplete evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

MAX_BUNDLE_BYTES = 10 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_RETAINED_ARTIFACT_BYTES = MAX_BUNDLE_BYTES - MAX_MANIFEST_BYTES
MAX_ARTIFACTS = 64


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _copy_private(source: Path, destination: Path) -> tuple[int, str]:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination.parent, 0o700)
    shutil.copyfile(source, destination)
    os.chmod(destination, 0o600)
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return destination.stat().st_size, digest


def _filter_jsonl(
    source: Path, destination: Path, *, session_id: int, task_id: int
) -> tuple[int, str, int]:
    selected: list[str] = []
    for line in source.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(item, dict):
            continue
        if item.get("session_id") != session_id or item.get("task_id") != task_id:
            continue
        selected.append(json.dumps(item, ensure_ascii=False, sort_keys=True))
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination.parent, 0o700)
    content = ("\n".join(selected) + ("\n" if selected else "")).encode("utf-8")
    with destination.open("wb") as handle:
        os.chmod(destination, 0o600)
        handle.write(content)
    os.chmod(destination, 0o600)
    return len(content), hashlib.sha256(content).hexdigest(), len(selected)


def collect(args: argparse.Namespace) -> dict[str, Any]:
    if len(args.artifact) + 2 > MAX_ARTIFACTS:
        raise ValueError(f"at most {MAX_ARTIFACTS - 2} explicit artifacts may be selected")
    output = Path(args.output).resolve()
    workspace = Path(args.model_workspace).resolve()
    if _inside(output, workspace):
        raise ValueError("evidence output must be outside the model workspace")
    if output.exists():
        raise FileExistsError(f"refusing to overwrite evidence bundle: {output}")
    _private_dir(output)

    events_dir = Path(args.events_dir).resolve()
    selected_sources = [
        (events_dir / f"session_{args.session_id}_task_{args.task_id}.jsonl", "events.jsonl", True),
        (
            events_dir
            / f"session_{args.session_id}_task_{args.task_id}_state_snapshots.jsonl",
            "state_snapshots.jsonl",
            True,
        ),
    ]
    for index, value in enumerate(args.artifact):
        selected_sources.append((Path(value).resolve(), f"selected/artifact-{index:02d}-{Path(value).name}", False))

    entries: list[dict[str, Any]] = []
    limitations: list[str] = []
    total_bytes = 0
    scanned_bytes = 0
    provider_evidence_count = 0
    completion_reached = False
    completion_provider_enabled = False
    completion_parser_linked = False
    for source, relative, is_jsonl in selected_sources:
        entry: dict[str, Any] = {
            "source_name": source.name,
            "bundle_path": relative,
            "selected_by": "session_task_identity" if is_jsonl else "explicit_path",
            "retained": False,
        }
        if not source.is_file():
            entry["status"] = "missing"
            limitations.append(f"selected source missing: {source.name}")
            entries.append(entry)
            continue
        source_size = source.stat().st_size
        if scanned_bytes + source_size > MAX_BUNDLE_BYTES:
            entry["status"] = "source_scan_cap_exceeded"
            limitations.append(f"source scan cap prevented inspecting {source.name}")
            entries.append(entry)
            continue
        scanned_bytes += source_size
        if total_bytes + source_size > MAX_RETAINED_ARTIFACT_BYTES:
            entry["status"] = "storage_cap_exceeded"
            limitations.append(f"storage cap prevented retaining {source.name}")
            entries.append(entry)
            continue
        target = output / relative
        if is_jsonl:
            size, digest, rows = _filter_jsonl(
                source,
                target,
                session_id=args.session_id,
                task_id=args.task_id,
            )
            entry["selected_rows"] = rows
            if rows == 0:
                limitations.append(f"no records matched session/task in {source.name}")
            if relative == "events.jsonl" and size:
                for line in target.read_text(encoding="utf-8").splitlines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    details = event.get("details") if isinstance(event, dict) else None
                    if not isinstance(details, dict):
                        continue
                    if "completion_repair_provider_evidence" in details:
                        completion_reached = True
                        completion_provider_enabled = (
                            details.get("completion_repair_provider_evidence") == "enabled"
                        )
        else:
            size, digest = _copy_private(source, target)
            try:
                payload = json.loads(target.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                identity = payload.get("identity") or payload.get("correlation") or {}
                expected = {
                    "project_id": args.project_id,
                    "task_id": args.task_id,
                    "session_id": args.session_id,
                    "task_execution_id": args.task_execution_id,
                }
                mismatches = [
                    key
                    for key, value in expected.items()
                    if identity.get(key) is not None and identity.get(key) != value
                ]
                missing = [key for key in expected if identity.get(key) is None]
                entry["identity_status"] = (
                    "mismatch" if mismatches else "incomplete" if missing else "matched"
                )
                entry["identity_missing"] = missing
                if mismatches:
                    limitations.append(f"identity mismatch in explicit artifact {source.name}")
                if missing:
                    limitations.append(f"identity fields missing in explicit artifact {source.name}")
                completeness = payload.get("completeness")
                persistence = payload.get("evidence_persistence")
                if isinstance(completeness, dict) and completeness.get("status") != "complete":
                    limitations.append(f"provider evidence marked incomplete: {source.name}")
                if isinstance(persistence, dict) and persistence.get("status") != "complete":
                    limitations.append(f"provider evidence persistence incomplete: {source.name}")
                if str(payload.get("schema_version") or "").endswith(
                    "provider_response_evidence.v1"
                ):
                    provider_evidence_count += 1
                    request = payload.get("request") or {}
                    wire = request.get("wire_payload") if isinstance(request, dict) else None
                    if not isinstance(wire, dict) or not wire.get("retained") or wire.get("truncated"):
                        limitations.append(f"actual serialized provider request unavailable or truncated: {source.name}")
                    serialized_request = request.get("serialized_request") if isinstance(request, dict) else None
                    if not isinstance(serialized_request, dict) or not serialized_request.get("observed") or not serialized_request.get("matches_adapter_payload"):
                        limitations.append(f"HTTPX serialized request boundary was not verified: {source.name}")
                    outcomes = payload.get("stage_outcomes") or {}
                    stage = identity.get("stage")
                    scope = payload.get("capture_scope")
                    if stage == "plan_target_selection" and not isinstance(
                        outcomes.get("target_selection_parse"), dict
                    ):
                        limitations.append(f"target selection parser outcome not linked: {source.name}")
                    if scope in {"planning_generation", "planning_repair"}:
                        parsed = payload.get("planning_parse") or {}
                        if parsed.get("status") == "not_reached":
                            limitations.append(f"Planning parse outcome not linked: {source.name}")
                    if scope == "debug_repair" and not isinstance(
                        payload.get("debug_repair"), dict
                    ):
                        limitations.append(f"Debug Repair decision not linked: {source.name}")
                    if scope == "completion_repair":
                        completion_parser_linked = isinstance(
                            outcomes.get("completion_repair_parse"), dict
                        )
            else:
                entry["identity_status"] = "unavailable_non_json"
                limitations.append(f"identity could not be inspected for {source.name}")
        total_bytes += size
        entry.update({"retained": True, "status": "retained", "bytes": size, "sha256": digest})
        entries.append(entry)

    if provider_evidence_count == 0:
        limitations.append("no normal-adapter provider request/response artifact selected")
    if completion_reached and not completion_provider_enabled:
        limitations.append("Completion Repair was reached without supported provider capture")
    if completion_reached and completion_provider_enabled and not completion_parser_linked:
        limitations.append("Completion Repair parser outcome artifact was not selected or linked")

    manifest = {
        "schema_version": "canonical_evaluation_evidence_bundle.v1",
        "case_id": args.case_id,
        "repository_sha": args.repository_sha,
        "project_id": args.project_id,
        "task_id": args.task_id,
        "session_id": args.session_id,
        "task_execution_id": args.task_execution_id,
        "retention_policy": {
            "scope": "one explicitly selected case/task/session/execution bundle",
            "max_bytes": MAX_BUNDLE_BYTES,
            "max_artifacts": MAX_ARTIFACTS,
            "cleanup_owner": "operator removes the protected bundle after scoring and architect review",
        },
        "bundle_bytes": total_bytes,
        "bundle_complete": not limitations,
        "limitations": limitations,
        "artifacts": entries,
    }
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    os.chmod(output, 0o700)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--repository-sha", required=True)
    parser.add_argument("--project-id", required=True, type=int)
    parser.add_argument("--task-id", required=True, type=int)
    parser.add_argument("--session-id", required=True, type=int)
    parser.add_argument("--task-execution-id", required=True, type=int)
    parser.add_argument("--events-dir", required=True, help="authoritative events family directory")
    parser.add_argument("--model-workspace", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--artifact", action="append", default=[], help="explicit response, Change Set manifest, verifier result, or other selected artifact")
    args = parser.parse_args()
    result = collect(args)
    print(json.dumps({"bundle_complete": result["bundle_complete"], "bundle_bytes": result["bundle_bytes"], "limitations": result["limitations"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
