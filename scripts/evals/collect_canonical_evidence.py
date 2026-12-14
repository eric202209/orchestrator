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
import re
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


IDENTITY_KEYS = ("project_id", "task_id", "session_id", "task_execution_id")
CHANGE_SET_MANIFEST_SCHEMA = "openclaw.task_execution_change_set_artifact.v1"
_CONTROL_FILE_IDENTITY = re.compile(
    r"^(?:verification_)?session_(?P<session_id>\d+)_task_(?P<task_id>\d+)"
    r"(?:_execution_(?P<task_execution_id>\d+))?(?:_[a-z_]+)?\.jsonl?$"
)


def _control_path_identity(source: Path, control_root: Path | None) -> dict[str, int]:
    """Identity encoded by the producers' control-state layout.

    Only paths inside the control-state root of the supplied event journal
    (``.../projects/<project_id>``) are recognized, using the existing owners'
    directory and file names; anything else yields no identity.
    """

    if control_root is None or not control_root.name.isdigit():
        return {}
    try:
        parts = source.resolve().relative_to(control_root).parts
    except ValueError:
        return {}
    found = {"project_id": int(control_root.name)}
    if len(parts) == 3 and parts[0] == "change-sets" and parts[2] == "manifest.json":
        if parts[1].isdigit():
            found["task_execution_id"] = int(parts[1])
    elif len(parts) >= 3 and parts[0] == "debug-repair-evidence":
        execution = parts[1].removeprefix("execution-")
        if parts[1].startswith("execution-") and execution.isdigit():
            found["task_execution_id"] = int(execution)
    elif len(parts) == 2 and parts[0] in {"discovery-contract-capture", "events"}:
        match = _CONTROL_FILE_IDENTITY.match(parts[1])
        if match:
            found.update(
                {key: int(value) for key, value in match.groupdict().items() if value}
            )
    return found


def _identity_observations(
    source: Path,
    payload: Any,
    rows: list[dict[str, Any]] | None,
    control_root: Path | None,
) -> list[tuple[str, str, Any]]:
    """(source label, key, value) for every recognized identity statement."""

    observed: list[tuple[str, str, Any]] = []

    def _take(label: str, mapping: Any) -> None:
        if isinstance(mapping, dict):
            for key in IDENTITY_KEYS:
                if mapping.get(key) is not None:
                    observed.append((label, key, mapping[key]))

    if isinstance(payload, dict):
        _take("artifact_identity", payload.get("identity"))
        debug_repair = payload.get("debug_repair")
        if isinstance(debug_repair, dict):
            _take("debug_repair_identity", debug_repair.get("identity"))
        if payload.get("schema") == CHANGE_SET_MANIFEST_SCHEMA:
            _take("change_set_manifest", payload)
    for row in rows or []:
        _take("jsonl_rows", row)
    for key, value in _control_path_identity(source, control_root).items():
        observed.append(("control_path", key, value))
    return observed


def _reconcile_identity(
    observed: list[tuple[str, str, Any]], expected: dict[str, int]
) -> dict[str, Any]:
    sources: dict[str, set[str]] = {key: set() for key in IDENTITY_KEYS}
    conflicts: list[dict[str, Any]] = []
    for label, key, value in observed:
        if str(value) != str(expected[key]):
            conflicts.append({"key": key, "source": label, "value": value})
        else:
            sources[key].add(label)
    missing = [key for key in IDENTITY_KEYS if not sources[key]]
    return {
        "identity_status": (
            "mismatch" if conflicts else "incomplete" if missing else "matched"
        ),
        "identity_confirmed_by": {
            key: sorted(labels) for key, labels in sources.items() if labels
        },
        "identity_missing": missing,
        "identity_conflicts": conflicts,
    }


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


def _selection_requests(
    path: Path, *, session_id: int, task_id: int
) -> tuple[int, str]:
    """Sum Target Selection requests from an exported log_entries JSON list."""

    content = path.read_bytes()
    total = 0
    for row in json.loads(content):
        if not isinstance(row, dict):
            continue
        if row.get("session_id") != session_id or row.get("task_id") != task_id:
            continue
        metadata = row.get("log_metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                continue
        if not isinstance(metadata, dict):
            continue
        requests = metadata.get("requests")
        if metadata.get("stage") == "plan_target_selection" and isinstance(
            requests, int
        ):
            total += max(requests, 0)
    return total, hashlib.sha256(content).hexdigest()


def _reconcile_inference(
    events_path: Path | None,
    supplied: list[dict[str, Any]],
    *,
    completion_reached: bool,
    selection_requests: int | None,
) -> dict[str, Any]:
    """Compare provider calls the journal shows as reached with supplied artifacts.

    Reach comes only from existing journal identities. Debug Repair is matched
    by its logical request id; the other stages are lower-bound counts.
    Target Selection reach is recorded only in log entries, so it is
    unobservable unless their export is supplied. Discovery has its own
    capture owner and is not reconciled here.
    """

    reached = {"planning": 0, "plan_target_selection": 0, "completion_repair": 0}
    debug_request_ids: list[str] = []
    observable = events_path is not None and events_path.is_file()
    if observable:
        plan_validated = False
        for line in events_path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            details = event.get("details") if isinstance(event, dict) else None
            if not isinstance(details, dict):
                continue
            event_type = event.get("event_type")
            if event_type == "validation_result" and details.get("stage") == "plan":
                plan_validated = True
            elif event_type == "planning_repair_arbitration":
                reached["planning"] += 1
            for request_id in details.get("debug_repair_request_ids") or []:
                if str(request_id) not in debug_request_ids:
                    debug_request_ids.append(str(request_id))
        reached["planning"] += 1 if plan_validated else 0
        reached["completion_repair"] = 1 if completion_reached else 0
        reached["plan_target_selection"] = selection_requests or 0

    supplied_counts = dict.fromkeys(reached, 0)
    supplied_debug: set[str] = set()
    for call in supplied:
        if call["scope"] == "debug_repair":
            supplied_debug.add(call["provider_call_id"].removeprefix("debug-repair-"))
        elif call["scope"] == "completion_repair":
            supplied_counts["completion_repair"] += 1
        elif call["stage"] == "plan_target_selection":
            supplied_counts["plan_target_selection"] += 1
        else:
            supplied_counts["planning"] += 1

    def _status(expected: int, count: int, *, visible: bool = True) -> str:
        if not observable or not visible:
            return "reach_unobservable"
        if expected == 0:
            return "not_reached" if count == 0 else "supplied_without_journal_reach"
        return "evidenced" if count >= expected else "reached_without_evidence"

    stages: dict[str, dict[str, Any]] = {
        name: {
            "reached_lower_bound": reached[name],
            "supplied": supplied_counts[name],
            "status": _status(
                reached[name],
                supplied_counts[name],
                visible=name != "plan_target_selection"
                or selection_requests is not None,
            ),
        }
        for name in reached
    }
    missing_debug = [item for item in debug_request_ids if item not in supplied_debug]
    if missing_debug and observable:
        debug_status = "reached_without_evidence"
    else:
        debug_status = _status(len(debug_request_ids), len(supplied_debug))
    stages["debug_repair"] = {
        "reached_request_ids": debug_request_ids,
        "supplied": len(supplied_debug),
        "missing_request_ids": missing_debug,
        "status": debug_status,
    }
    return {
        "reach_source": "session/task event journal; Target Selection: log entries",
        "discovery": "not_reconciled: Discovery uses its own capture owner",
        "stages": stages,
    }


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
    # Path-derived identity is recognized only under the journal's own
    # control-state root (``.../projects/<project_id>/events``).
    control_root = events_dir.parent if events_dir.name == "events" else None
    expected_identity = {
        "project_id": args.project_id,
        "task_id": args.task_id,
        "session_id": args.session_id,
        "task_execution_id": args.task_execution_id,
    }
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
    supplied_provider_calls: list[dict[str, Any]] = []
    events_retained: Path | None = None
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
            if relative == "events.jsonl":
                events_retained = target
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
            payload: Any = None
            rows: list[dict[str, Any]] | None = None
            try:
                text = target.read_text(encoding="utf-8")
                if source.suffix == ".jsonl":
                    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
                    if not all(isinstance(row, dict) for row in rows):
                        rows = None
                else:
                    payload = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload, rows = None, None
            if isinstance(payload, dict) or rows is not None:
                reconciled = _reconcile_identity(
                    _identity_observations(source, payload, rows, control_root),
                    expected_identity,
                )
                entry.update(reconciled)
                if reconciled["identity_conflicts"]:
                    limitations.append(f"identity mismatch in explicit artifact {source.name}")
                if reconciled["identity_missing"]:
                    limitations.append(
                        f"identity unverifiable in explicit artifact {source.name}: "
                        + ", ".join(reconciled["identity_missing"])
                    )
            if isinstance(payload, dict):
                identity = payload.get("identity") or payload.get("correlation") or {}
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
                    supplied_provider_calls.append(
                        {
                            "scope": payload.get("capture_scope"),
                            "stage": identity.get("stage"),
                            "provider_call_id": str(
                                (payload.get("correlation") or {}).get(
                                    "provider_call_id"
                                )
                                or ""
                            ),
                        }
                    )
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
            elif rows is None:
                entry["identity_status"] = "unavailable_non_json"
                limitations.append(f"identity could not be inspected for {source.name}")
        total_bytes += size
        entry.update({"retained": True, "status": "retained", "bytes": size, "sha256": digest})
        entries.append(entry)

    if provider_evidence_count == 0:
        limitations.append("no normal-adapter provider request/response artifact selected")
    selection_requests = None
    log_entries_sha256 = None
    if getattr(args, "log_entries", None):
        log_entries = Path(args.log_entries).resolve()
        if not log_entries.is_file():
            limitations.append("selected source missing: log entries export")
        elif log_entries.stat().st_size > MAX_BUNDLE_BYTES:
            limitations.append("source scan cap prevented inspecting log entries")
        else:
            try:
                selection_requests, log_entries_sha256 = _selection_requests(
                    log_entries, session_id=args.session_id, task_id=args.task_id
                )
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                limitations.append("log entries export is not a JSON list")
    reconciliation = _reconcile_inference(
        events_retained,
        supplied_provider_calls,
        completion_reached=completion_reached,
        selection_requests=selection_requests,
    )
    reconciliation["log_entries_sha256"] = log_entries_sha256
    for name, stage in reconciliation["stages"].items():
        if stage["status"] in {"reached_without_evidence", "reach_unobservable"}:
            limitations.append(f"inference boundary {name}: {stage['status']}")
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
        "inference_reconciliation": reconciliation,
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
    parser.add_argument(
        "--log-entries",
        help="exported log_entries JSON list; Target Selection reach source",
    )
    parser.add_argument("--artifact", action="append", default=[], help="explicit response, Change Set manifest, verifier result, or other selected artifact")
    args = parser.parse_args()
    result = collect(args)
    print(json.dumps({"bundle_complete": result["bundle_complete"], "bundle_bytes": result["bundle_bytes"], "limitations": result["limitations"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
