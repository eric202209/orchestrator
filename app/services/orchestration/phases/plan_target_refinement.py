"""P47-CORE-14: Plan-target evidence for the existing single Planning repair.

A candidate Plan is also a selection: it names the files it will change.  When
post-Plan grounding rejects it (class ``plan_target_ungroundable``) because
the author never saw those targets, this module puts the target's actual
source, from the shared projection, into the Planning-visible materialization
before the existing repair runs.  It grants no authority: the repaired Plan is
re-grounded and validated exactly as before.

* A ``replace_in_file`` whose ``old`` text occurs exactly once is located
  deterministically (zero requests).
* A target within the per-file source bound is shown whole (zero requests).
* Otherwise, for at most two named Python targets, one bounded, non-renewable
  read-only selection request asks the model to pick symbols from a
  ``symbol_regions`` outline.  The response contract is ``{"regions":
  [{"path", "symbol"}]}`` and nothing else; resolution is deterministic.
* Every outcome (resolved, truncated, unsupported, unresolved, omitted) is
  reported truthfully and bounded.

P50-CORE-15: a hidden post-Plan record (``planning_visible=False``) that the
final repair request rendered complete becomes Planning-visible for the
repaired Plan's validation; nothing else changes visibility.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from app.config import settings
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.phases.post_plan_source_grounding import (
    _plan_mutation_targets,
)
from app.services.orchestration.planning.discovery_contract_capture import (
    DiscoveryContractCapture,
)
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_MAX_OUTPUT_TOKENS,
    DISCOVERY_PROVIDER_TIMEOUT_SECONDS,
    _default_discovery_capture_path,
)
from app.services.orchestration.planning.source_materialization import (
    MAX_SELECTED_REGIONS,
    REGION_ORIGIN_PLAN_OLD_TEXT,
    REGION_ORIGIN_OUTLINE,
    REGION_ORIGIN_PLAN_TARGET,
    SOURCE_STATUS_EXISTING,
    PlannerSourceMaterialization,
    SourceRegionPick,
    build_structural_selection_outline,
    project_source_regions,
    python_symbol_definitions,
    resolve_python_symbol,
)

MAX_SELECTION_TARGETS = 2
MAX_SELECTED_SYMBOLS = 4
MAX_OUTLINE_BYTES = 4096
MAX_SELECTION_TASK_BYTES = 1000
MAX_SELECTION_RESPONSE_BYTES = 2048
SELECTION_STAGE = "plan_target_selection"
# The selection turn reuses the bounded Discovery transport, including its
# native-tool suppression, which is keyed on this label.
SELECTION_DIAGNOSTIC_LABEL = "PLANNING_DISCOVERY"


def _bounded(text: str, maximum: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= maximum:
        return text
    return encoded[:maximum].decode("utf-8", errors="ignore") + "\n[truncated]"


def _read_target(root: Path, relative_path: str) -> bytes | None:
    path = (root / relative_path).resolve()
    try:
        path.relative_to(root)
        if not path.is_file() or path.is_symlink():
            return None
        return path.read_bytes()
    except (OSError, ValueError):
        return None


def _region_around(
    relative_path: str, raw: bytes, first: int, last: int, origin: str, room: int
) -> SourceRegionPick:
    """The definition around these lines, or their surroundings if it is large."""

    table = raw.splitlines(keepends=True)
    enclosing = [
        (region.end_line - region.start_line, qualified, region)
        for qualified, regions in python_symbol_definitions(relative_path, raw).items()
        for region in regions
        if region.start_line <= first
        and last <= region.end_line
        and sum(map(len, table[region.start_line - 1 : region.end_line])) <= room
    ]
    if enclosing:
        _, qualified, region = min(enclosing, key=lambda item: item[0])
        lines = range(region.start_line, region.end_line + 1)
    else:
        qualified = ""
        lines = range(max(1, first - 20), min(len(table), last + 20) + 1)
    return SourceRegionPick(
        path=relative_path,
        label=qualified or f"lines around {first}",
        origin=origin,
        lines=tuple(lines),
    )


def _nearest_line(text: str, old: str) -> int | None:
    """The file's line for an ``old`` that is not exactly there.

    A Plan usually misremembers a few characters: one longer line that both
    contain, and the file only once, still says which place it meant.
    """

    lines = [line.strip() for line in text.splitlines()]
    shared = [
        line
        for line in (item.strip() for item in old.splitlines())
        if len(line) >= 8 and lines.count(line) == 1
    ]
    return lines.index(max(shared, key=len)) + 1 if shared else None


def _old_text_picks(
    relative_path: str, raw: bytes, old_texts: tuple[str, ...], room: int
) -> list[SourceRegionPick]:
    """The regions the Plan's ``old`` texts mean; no request needed."""

    text = raw.decode("utf-8", errors="replace")
    picks: list[SourceRegionPick] = []
    for old in old_texts:
        if text.count(old) == 1:
            first = text.count("\n", 0, text.index(old)) + 1
            last = first + old.rstrip("\n").count("\n")
            origin = REGION_ORIGIN_PLAN_OLD_TEXT
        elif len(raw) > room and (nearest := _nearest_line(text, old)) is not None:
            first = last = nearest
            origin = REGION_ORIGIN_PLAN_TARGET
        else:
            continue
        pick = _region_around(relative_path, raw, first, last, origin, room)
        if all(pick.lines != other.lines for other in picks):
            picks.append(pick)
    return picks


def build_selection_outline(
    targets: dict[str, bytes],
) -> tuple[str, dict[str, Any]]:
    """Bounded shared structural outline; omitted symbols are counted."""

    return build_structural_selection_outline(
        targets,
        maximum_bytes=MAX_OUTLINE_BYTES,
    )


def build_selection_prompt(task: str, outline: str) -> str:
    return "\n".join(
        [
            "## PLAN TARGET SELECTION",
            "Your Plan's replace_in_file old text does not match exactly one "
            "place in the current source of the files below, which you have "
            "not seen.",
            "Choose the functions or classes whose current source you need "
            "to write a correct change. This turn is read-only.",
            "## TASK",
            _bounded(task, MAX_SELECTION_TASK_BYTES),
            "## OUTLINE",
            outline,
            "## RESPONSE CONTRACT",
            'Return exactly one JSON object: {"regions": [{"path": "<path>", '
            '"symbol": "<name>"}]}',
            f"At most {MAX_SELECTED_SYMBOLS} regions. Use only paths and symbol "
            "names from the outline. No other keys, prose or commands.",
        ]
    )


def parse_selection_response(
    text: Any, offered_paths: set[str]
) -> tuple[tuple[tuple[str, str], ...], str | None]:
    """Strict ``{"regions": [{"path", "symbol"}]}`` parse; no extraction."""

    if not isinstance(text, str) or not text.strip():
        return (), "selection_response_empty"
    if len(text.encode("utf-8")) > MAX_SELECTION_RESPONSE_BYTES:
        return (), "selection_response_oversized"
    try:
        payload = json.loads(text.strip())
    except (TypeError, ValueError):
        return (), "selection_response_malformed"
    if not isinstance(payload, dict) or set(payload) != {"regions"}:
        return (), "selection_response_malformed"
    regions = payload["regions"]
    if not isinstance(regions, list) or not regions:
        return (), "selection_response_malformed"
    if len(regions) > MAX_SELECTED_SYMBOLS:
        return (), "selection_too_many_regions"
    selected: list[tuple[str, str]] = []
    for item in regions:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "symbol"}
            or not isinstance(item["path"], str)
            or not isinstance(item["symbol"], str)
        ):
            return (), "selection_response_malformed"
        if item["path"] not in offered_paths:
            return (), "selection_path_not_offered"
        selected.append((item["path"], item["symbol"].strip()))
    return tuple(dict.fromkeys(selected)), None


def _request_selection(
    ctx: Any, prompt: str, planning_timeout_seconds: int
) -> tuple[str | None, str | None, str | None]:
    """One bounded request over the existing Discovery transport and capture."""

    from app.services.orchestration.planning.planner import PlannerService

    capture = None
    contract = PlannerService.planning_generation_invocation_options(
        ctx.runtime_service
    )
    adapter_evidence_path = (
        contract.provider_response_evidence_path if contract is not None else None
    )
    # When the normal adapter's private evidence is enabled, it owns the exact
    # request/response. Avoid a duplicate raw-body Discovery capture.
    capture_path = (
        None if adapter_evidence_path else _default_discovery_capture_path(ctx)
    )
    if capture_path is not None:
        capture_path = capture_path.with_name(
            capture_path.stem + f"_{SELECTION_STAGE}.json"
        )
        try:
            capture = DiscoveryContractCapture(capture_path, action_sequence=1)
            capture.record_discovery_request(
                user_prompt=prompt,
                diagnostic_label=SELECTION_DIAGNOSTIC_LABEL,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                task_execution_id=ctx.task_execution_id,
            )
        except (OSError, TypeError, ValueError):
            capture = None
    options: RuntimeInvocationOptions | None = None
    if bool(getattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)):
        options = RuntimeInvocationOptions(
            extra_provider_options={"response_format": {"type": "json_object"}}
        )
    # Target Selection owns its output budget. Planning contributes only the
    # reasoning and evidence controls available for this request.
    options = replace(
        options or RuntimeInvocationOptions(),
        reasoning_enabled=(
            contract.reasoning_enabled if contract is not None else False
        ),
        max_output_tokens=DISCOVERY_MAX_OUTPUT_TOKENS,
        provider_response_evidence_path=adapter_evidence_path,
        provider_response_evidence_correlation_id=(
            contract.provider_response_evidence_correlation_id
            if contract is not None
            else None
        ),
    )
    extra = {"invocation_options": options} if options is not None else {}
    try:
        result = asyncio.run(
            PlannerService._execute_task_with_planning_lock(
                ctx.runtime_service,
                prompt,
                timeout_seconds=min(
                    planning_timeout_seconds, DISCOVERY_PROVIDER_TIMEOUT_SECONDS
                ),
                reuse_task_session=False,
                direct_planning_state={"direct_unavailable": True},
                diagnostic_label=SELECTION_DIAGNOSTIC_LABEL,
                diagnostic_metadata={
                    "session_id": ctx.session_id,
                    "task_id": ctx.task_id,
                    "task_execution_id": ctx.task_execution_id,
                    "stage": SELECTION_STAGE,
                    "response_mode": "structured_json",
                },
                **extra,
            )
        )
    except Exception as exc:  # provider failure keeps the existing repair path
        if capture is not None:
            capture.record_error(layer="provider", reason=str(exc))
        return None, "selection_provider_failed", None
    output = result.get("output") if isinstance(result, dict) else None
    diagnostics = (
        result.get("runtime_diagnostics") or result.get("diagnostics")
        if isinstance(result, dict)
        else None
    )
    response_evidence = (
        diagnostics.get("provider_response_evidence")
        if isinstance(diagnostics, dict)
        else None
    )
    evidence_path = (
        str(response_evidence.get("path"))
        if isinstance(response_evidence, dict) and response_evidence.get("path")
        else None
    )
    if capture is not None:
        try:
            capture.record_runtime_output(output)
        except (OSError, TypeError, ValueError):
            capture = None
    if not isinstance(result, dict) or result.get("status") != "completed":
        return None, "selection_provider_failed", evidence_path
    text = output if isinstance(output, str) else None
    if isinstance(output, dict):
        # A structured transport may already have decoded the JSON object.
        text = (
            json.dumps(output, separators=(",", ":"))
            if "regions" in output
            else output.get("content") or output.get("text")
        )
    if capture is not None:
        try:
            capture.record_parser_input(str(text or ""))
        except (OSError, TypeError, ValueError):
            pass
    return text, None, evidence_path


def _record_selection_parse_evidence(
    evidence_path: str | None,
    *,
    status: str,
    reason: str | None,
    selected: tuple[tuple[str, str], ...] = (),
    output: str | None = None,
) -> None:
    if not evidence_path:
        return
    try:
        from app.services.observability.planning_provider_evidence import (
            PlanningRepairResponseEvidence,
        )

        evidence = PlanningRepairResponseEvidence.load(evidence_path)
        evidence.record_stage_outcome(
            "target_selection_parse",
            {
                "status": status,
                "reason": reason,
                "selected_count": len(selected),
                "output_chars": len(output or ""),
                "output_sha256": hashlib.sha256(
                    (output or "").encode("utf-8")
                ).hexdigest(),
            },
        )
    except Exception:
        # Capture is best-effort; selection decisions retain their existing path.
        return


def _refit_visible_materialization(
    materialization: PlannerSourceMaterialization,
    root: Path,
    picks: tuple[SourceRegionPick, ...],
) -> tuple[PlannerSourceMaterialization, list[dict[str, Any]]]:
    """Show the rejected Plan's regions beside the evidence shown so far."""

    target_paths = {pick.path for pick in picks}
    visible_files = [
        item
        for item in materialization.files
        if item.planning_visible and item.content is not None
    ]
    visible_paths = {item.relative_path for item in visible_files}
    new_target_paths = target_paths - visible_paths

    # Keep the existing file-count limit while reserving slots for the rejected
    # Plan's source files.
    existing_path_order = list(
        dict.fromkeys(item.relative_path for item in visible_files)
    )
    existing_path_limit = max(0, materialization.maximum_files - len(new_target_paths))
    admitted_existing_paths = set(existing_path_order[:existing_path_limit])
    earlier: list[SourceRegionPick] = []
    expected = {item.relative_path for item in visible_files if item.expected}
    for item in visible_files:
        if item.relative_path not in admitted_existing_paths:
            continue
        spans = [(span.start_line, span.end_line, span) for span in item.spans] or (
            [(item.start_line, item.end_line, None)]
            if item.start_line is not None
            else []
        )
        if spans and all(
            getattr(span, "origin", None) == REGION_ORIGIN_OUTLINE
            for _, _, span in spans
        ):
            earlier.append(
                SourceRegionPick(
                    path=item.relative_path,
                    label=spans[0][2].label or "signatures",
                    origin=REGION_ORIGIN_OUTLINE,
                    lines=tuple(
                        number
                        for start, end, _ in spans
                        for number in range(start, end + 1)
                    ),
                    outline=True,
                )
            )
            continue
        for start, end, span in spans:
            earlier.append(
                SourceRegionPick(
                    path=item.relative_path,
                    label=(getattr(span, "label", None) or "earlier visible source"),
                    origin=(
                        getattr(span, "origin", None) or "planning_materialization"
                    ),
                    lines=tuple(range(start, end + 1)),
                )
            )
    expected.update(
        item.relative_path
        for item in materialization.files
        if item.relative_path in target_paths and item.expected
    )
    # The repair cannot succeed without the regions the rejected Plan targets;
    # earlier evidence keeps what is left.
    projected, report = project_source_regions(
        root,
        (*picks, *earlier),
        priority_picks=len(picks),
        workspace_identity=materialization.workspace_identity,
        budget_bytes=materialization.maximum_total_source_bytes,
        expected_paths=expected,
        maximum_files=materialization.maximum_files,
    )
    files = projected
    # Earlier report entries for re-projected paths would double-count source.
    replaced_paths = {item.relative_path for item in visible_files} | target_paths
    earlier_report = tuple(
        entry
        for entry in materialization.region_report
        if entry.get("path") not in replaced_paths
    )
    refit = replace(
        materialization,
        files=files,
        materialized_source_bytes=sum(
            int(item.included_source_bytes or 0)
            for item in files
            if item.content is not None
        ),
        hidden_verification_source_bytes=0,
        region_report=(*earlier_report, *report),
    )
    return refit, list(report)


def refine_plan_target_evidence(
    *,
    ctx: Any,
    retry_state: Any,
    planning_timeout_seconds: int,
    emit_phase_event: Callable[..., Any],
) -> dict[str, Any]:
    """Make the rejected Plan's targets visible to the one existing repair."""

    materialization = getattr(ctx, "planner_source_materialization", None)
    if not isinstance(materialization, PlannerSourceMaterialization):
        return {"outcome": "no_source_materialization", "requests": 0}
    root = Path(ctx.orchestration_state.project_dir).resolve()
    targets, _ = _plan_mutation_targets(ctx.orchestration_state.plan)
    visible = {
        item.relative_path
        for item in materialization.files
        if item.planning_visible
        and item.status == SOURCE_STATUS_EXISTING
        and not item.truncated
    }
    candidates: dict[str, tuple[bytes, tuple[str, ...]]] = {}
    for target in targets:
        if (
            "replace_in_file" not in target.operation_names
            or target.path.value in visible
        ):
            continue
        raw = _read_target(root, target.path.value)
        if raw is not None:
            candidates[target.path.value] = (raw, target.replace_old_texts)
    report: dict[str, Any] = {"requests": 0, "targets": sorted(candidates)}
    if not candidates:
        report["outcome"] = "no_unseen_replace_target"
        return report
    if len(candidates) > MAX_SELECTION_TARGETS:
        report["outcome"] = "too_many_targets"
        return report

    picks: list[SourceRegionPick] = []
    unresolved: dict[str, bytes] = {}
    # Each edit of the rejected Plan gets a fair part of the visible source.
    edits = sum(len(old_texts) for _, old_texts in candidates.values())
    room = materialization.maximum_total_source_bytes // max(2, edits)
    for path, (raw, old_texts) in candidates.items():
        located = _old_text_picks(path, raw, old_texts, room)
        if not located and 0 < len(raw) <= materialization.maximum_bytes_per_file:
            located = [
                SourceRegionPick(
                    path=path,
                    label="complete file",
                    origin=REGION_ORIGIN_PLAN_TARGET,
                    lines=tuple(range(1, len(raw.splitlines()) + 1)),
                )
            ]
        if located:
            picks.extend(located)
        else:
            unresolved[path] = raw
    outcomes: list[dict[str, Any]] = []
    if unresolved:
        selectable = {
            path: raw
            for path, raw in unresolved.items()
            if python_symbol_definitions(path, raw)
        }
        for path in sorted(set(unresolved) - set(selectable)):
            outcomes.append(
                {"path": path, "status": "structural_selection_unsupported"}
            )
        if selectable and getattr(retry_state, "plan_target_selection_used", False):
            report["selection"] = "selection_already_used"
        elif selectable:
            outline, outline_meta = build_selection_outline(selectable)
            prompt = build_selection_prompt(str(ctx.prompt or ""), outline)
            report.update(outline_meta, selection_prompt_bytes=len(prompt.encode()))
            retry_state.plan_target_selection_used = True
            report["requests"] = 1
            text, failure, evidence_path = _request_selection(
                ctx, prompt, planning_timeout_seconds
            )
            selected: tuple[tuple[str, str], ...] = ()
            if failure is None:
                selected, failure = parse_selection_response(text, set(selectable))
            _record_selection_parse_evidence(
                evidence_path,
                status=(
                    "accepted"
                    if failure is None
                    else "provider_failed" if text is None else "rejected"
                ),
                reason=failure,
                selected=selected,
                output=text,
            )
            report["selection"] = failure or "selection_parsed"
            report["selected"] = [list(item) for item in selected]
            for path, symbol in selected:
                try:
                    qualified, lines = resolve_python_symbol(
                        path, selectable[path], symbol
                    )
                except ValueError as exc:
                    outcomes.append(
                        {"path": path, "symbol": symbol, "status": str(exc)}
                    )
                    continue
                picks.append(
                    SourceRegionPick(
                        path=path,
                        label=qualified,
                        origin=REGION_ORIGIN_PLAN_TARGET,
                        lines=lines,
                    )
                )
                outcomes.append(
                    {"path": path, "symbol": qualified, "status": "resolved"}
                )
    report["resolution"] = outcomes
    if not picks:
        report["outcome"] = "no_target_region_resolved"
    else:
        refit, regions = _refit_visible_materialization(
            materialization, root, tuple(picks)
        )
        ctx.planner_source_materialization = refit
        report["regions"] = regions
        target_regions = [
            entry
            for entry in regions
            if entry.get("origin") == REGION_ORIGIN_PLAN_TARGET
        ]
        report["target_regions"] = target_regions
        report["resolution_regions"] = [
            {
                "path": entry.get("path"),
                "label": entry.get("label"),
                "status": entry.get("status"),
                "region_lines": entry.get("region_lines"),
                "region_bytes": entry.get("region_bytes"),
                "shown_bytes": entry.get("shown_bytes"),
                "reason": entry.get("reason"),
            }
            for entry in target_regions
        ]
        report["outcome"] = (
            "target_evidence_region_incomplete"
            if any(entry.get("status") != "complete" for entry in target_regions)
            else "target_evidence_visible"
        )
        report["visible_source_bytes"] = refit.materialized_source_bytes
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Plan-target evidence prepared for bounded repair",
        details={"stage": SELECTION_STAGE, **report},
    )
    return report


def admit_repair_rendered_sources(
    materialization: Any, repair_source_evidence: Any
) -> tuple[Any, list[str]]:
    """P50-CORE-15: judge the repaired Plan by the source its author received.

    A hidden record becomes Planning-visible only when the final repair
    request carried its complete, untruncated content with the same hash and
    version, and the existing visible source bound still holds.  Anything else
    stays hidden, so GR2 and the grounding fence are unchanged.
    """

    if not isinstance(materialization, PlannerSourceMaterialization) or not (
        isinstance(repair_source_evidence, dict)
    ):
        return materialization, []
    rendered = {
        entry.get("relative_path"): entry
        for entry in repair_source_evidence.get("entering_materialization") or ()
        if isinstance(entry, dict)
        and entry.get("provider_rendering") == "complete_record"
    }
    visible_bytes = materialization.materialized_source_bytes
    files, admitted = [], []
    for item in materialization.files:
        entry = rendered.get(item.relative_path)
        content = (item.content or "").encode("utf-8")
        if (
            entry is not None
            and not item.planning_visible
            and item.status == SOURCE_STATUS_EXISTING
            and item.content is not None
            and not (item.truncated or item.truncated_before or item.truncated_after)
            and item.full_source_bytes == len(content)
            and entry.get("content_hash") == item.content_hash
            and entry.get("version_identity") == item.version_identity
            and entry.get("provider_rendered_sha256")
            == hashlib.sha256(content).hexdigest()
            and visible_bytes + len(content)
            <= materialization.maximum_total_source_bytes
        ):
            item = replace(item, planning_visible=True)
            visible_bytes += len(content)
            admitted.append(item.relative_path)
        files.append(item)
    if not admitted:
        return materialization, []
    return (
        replace(
            materialization,
            files=tuple(files),
            materialized_source_bytes=visible_bytes,
            hidden_verification_source_bytes=max(
                0,
                materialization.hidden_verification_source_bytes
                - (visible_bytes - materialization.materialized_source_bytes),
            ),
        ),
        admitted,
    )
