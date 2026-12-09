"""P47-CORE-14: Plan-target evidence for the existing single Planning repair.

A candidate Plan is also a selection: it names the files it will change.  When
post-Plan grounding rejects it (class ``plan_target_ungroundable``) because
the author never saw those targets, this module puts the target's actual
source, from the shared projection, into the Planning-visible materialization
before the existing repair runs.  It grants no authority: the repaired Plan is
re-grounded and validated exactly as before.

* A ``replace_in_file`` whose ``old`` text occurs exactly once is located
  deterministically (zero requests).
* Otherwise, for at most two named Python targets, one bounded, non-renewable
  read-only selection request asks the model to pick symbols from a
  ``symbol_regions`` outline.  The response contract is ``{"regions":
  [{"path", "symbol"}]}`` and nothing else; resolution is deterministic.
* Every outcome (resolved, truncated, unsupported, unresolved, displaced) is
  reported truthfully and bounded.
"""

from __future__ import annotations

import asyncio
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
    REGION_ORIGIN_PLAN_OLD_TEXT,
    REGION_ORIGIN_PLAN_TARGET,
    SELECTION_OMITTED_TOTAL_BUDGET,
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_OMITTED,
    PlannerSourceMaterialization,
    SourceRegionPick,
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
DISPLACED_REASON = "displaced_by_plan_target_evidence"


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


def _old_text_pick(
    relative_path: str, raw: bytes, old_texts: tuple[str, ...]
) -> SourceRegionPick | None:
    """Locate a Plan ``old`` that occurs exactly once; no request needed."""

    text = raw.decode("utf-8", errors="replace")
    for old in old_texts:
        if text.count(old) != 1:
            continue
        start = text.index(old)
        first = text.count("\n", 0, start) + 1
        last = first + old.count("\n")
        enclosing = [
            (region.end_line - region.start_line, qualified, region)
            for qualified, regions in python_symbol_definitions(
                relative_path, raw
            ).items()
            for region in regions
            if region.start_line <= first and last <= region.end_line
        ]
        if enclosing:
            _, qualified, region = min(enclosing, key=lambda item: item[0])
            lines = range(region.start_line, region.end_line + 1)
        else:
            qualified, lines = "", range(max(1, first - 20), last + 21)
        return SourceRegionPick(
            path=relative_path,
            label=qualified or f"lines around {first}",
            origin=REGION_ORIGIN_PLAN_OLD_TEXT,
            lines=tuple(lines),
        )
    return None


def build_selection_outline(
    targets: dict[str, bytes],
) -> tuple[str, dict[str, Any]]:
    """Bounded ``symbol_regions`` outline; omitted symbols are counted.

    One line per top-level definition with its lines; a class lists its
    members by name (``Class.member`` resolves deterministically), so large
    modules fit the bound.
    """

    lines: list[str] = []
    shown = omitted = 0
    size = 0
    budget = MAX_OUTLINE_BYTES - 64  # room for the truncation line
    for relative_path, raw in targets.items():
        definitions = python_symbol_definitions(relative_path, raw)
        header = f"path: {relative_path}"
        if size + len(header) + 1 > budget:
            omitted += len(definitions)
            continue
        lines.append(header)
        size += len(header) + 1
        members: dict[str, list[str]] = {}
        for qualified in definitions:
            owner, _, member = qualified.partition(".")
            if member and "." not in member:
                members.setdefault(owner, []).append(member)
        for qualified, regions in definitions.items():
            if "." in qualified:
                if (
                    qualified.split(".", 1)[0] not in definitions
                    or qualified.count(".") > 1
                ):
                    omitted += 1  # nested deeper than one class level
                continue
            region = regions[0]
            entry = (
                f"- {qualified} ({region.kind}) lines "
                f"{region.start_line}-{regions[-1].end_line}"
            )
            names = members.get(qualified, [])
            if names:
                entry += ": " + ", ".join(names)
            encoded = len(entry.encode("utf-8")) + 1
            if size + encoded > budget:
                omitted += 1 + len(names)
                continue
            lines.append(entry)
            size += encoded
            shown += 1 + len(names)
    if omitted:
        lines.append(f"outline truncated: {omitted} symbols not shown")
    outline = "\n".join(lines)
    return outline, {
        "outline_bytes": len(outline.encode("utf-8")),
        "symbols_shown": shown,
        "symbols_omitted": omitted,
    }


def build_selection_prompt(task: str, outline: str) -> str:
    return "\n".join(
        [
            "## PLAN TARGET SELECTION",
            "Your Plan's replace_in_file old text does not occur in the "
            "current source of the files below, and you have not seen them.",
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
) -> tuple[str | None, str | None]:
    """One bounded request over the existing Discovery transport and capture."""

    from app.services.orchestration.planning.planner import PlannerService

    capture = None
    capture_path = _default_discovery_capture_path(ctx)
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
    contract = PlannerService.planning_generation_invocation_options(
        ctx.runtime_service
    )
    if contract is not None:
        options = replace(
            options or RuntimeInvocationOptions(),
            reasoning_enabled=contract.reasoning_enabled,
            max_output_tokens=DISCOVERY_MAX_OUTPUT_TOKENS,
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
        return None, "selection_provider_failed"
    output = result.get("output") if isinstance(result, dict) else None
    if capture is not None:
        try:
            capture.record_runtime_output(output)
        except (OSError, TypeError, ValueError):
            capture = None
    if not isinstance(result, dict) or result.get("status") != "completed":
        return None, "selection_provider_failed"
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
    return text, None


def _refit_visible_materialization(
    materialization: PlannerSourceMaterialization,
    root: Path,
    picks: tuple[SourceRegionPick, ...],
) -> tuple[PlannerSourceMaterialization, list[dict[str, Any]]]:
    """Target regions first, earlier visible evidence after, one budget."""

    target_paths = {pick.path for pick in picks}
    base = [
        item
        for item in materialization.files
        if item.planning_visible and item.relative_path not in target_paths
    ]
    expected = {
        item.relative_path
        for item in materialization.files
        if item.relative_path in target_paths and item.expected
    }
    # Regions of a target file that Planning already showed stay as
    # lower-priority picks, so re-projecting the file never silently drops them.
    earlier: list[SourceRegionPick] = []
    for item in materialization.files:
        if (
            item.relative_path not in target_paths
            or not item.planning_visible
            or item.content is None
        ):
            continue
        spans = [(span.start_line, span.end_line, span) for span in item.spans] or (
            [(item.start_line, item.end_line, None)]
            if item.start_line is not None
            else []
        )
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
    projected, report = project_source_regions(
        root,
        (*picks, *earlier),
        workspace_identity=materialization.workspace_identity,
        budget_bytes=materialization.maximum_total_source_bytes,
        expected_paths=expected,
        maximum_files=min(MAX_SELECTION_TARGETS, materialization.maximum_files),
        priority_picks=len(picks),
    )
    remaining = materialization.maximum_total_source_bytes - sum(
        item.included_source_bytes for item in projected
    )
    slots = materialization.maximum_files - len(projected)
    kept = []
    displaced: list[dict[str, Any]] = []
    for item in base:
        size = int(item.included_source_bytes or 0) if item.content is not None else 0
        if slots > 0 and size <= remaining:
            kept.append(item)
            remaining -= size
            slots -= 1
            continue
        displaced.append(
            {
                "path": item.relative_path,
                "label": "earlier visible source",
                "origin": "planning_materialization",
                "region_lines": (
                    [item.start_line, item.end_line]
                    if item.start_line is not None
                    else None
                ),
                "status": "displaced",
                "reason": DISPLACED_REASON,
                "region_bytes": size,
                "shown_bytes": 0,
            }
        )
        if slots > 0:
            kept.append(
                replace(
                    item,
                    content=None,
                    content_hash=None,
                    status=SOURCE_STATUS_OMITTED,
                    truncated=False,
                    included_prompt_length=0,
                    included_source_bytes=0,
                    omission_reason=DISPLACED_REASON,
                    selection_strategy=SELECTION_OMITTED_TOTAL_BUDGET,
                    spans=(),
                )
            )
            slots -= 1
    files = (*projected, *kept)
    # Earlier report entries describe paths that are re-projected or displaced
    # now; only entries for untouched paths stay.
    replaced_paths = target_paths | {entry["path"] for entry in displaced}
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
        region_report=(*earlier_report, *report, *displaced),
    )
    return refit, [*report, *displaced]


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
    for path, (raw, old_texts) in candidates.items():
        pick = _old_text_pick(path, raw, old_texts)
        if pick is not None:
            picks.append(pick)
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
            text, failure = _request_selection(ctx, prompt, planning_timeout_seconds)
            selected: tuple[tuple[str, str], ...] = ()
            if failure is None:
                selected, failure = parse_selection_response(text, set(selectable))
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
        report["outcome"] = "target_evidence_visible"
        report["regions"] = regions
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
