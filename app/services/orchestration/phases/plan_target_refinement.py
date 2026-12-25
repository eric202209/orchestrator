"""Show a rejected Plan's targets to the correction of that Plan.

A candidate Plan is also a selection: it names the files it will change.  When
post-Plan grounding rejects it because the author never saw those targets, the
actual source of each target, from the shared projection, becomes part of the
Planning-visible materialization before the correction is asked for.  It grants
no authority: the corrected Plan is grounded and validated exactly as before.

P50-CORE-15: a hidden post-Plan record (``planning_visible=False``) that the
correction request rendered complete becomes Planning-visible for the corrected
Plan's validation; nothing else changes visibility.
"""

from __future__ import annotations

import ast
import hashlib
import keyword
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.phases.post_plan_source_grounding import (
    _plan_mutation_targets,
)
from app.services.orchestration.planning.source_materialization import (
    REGION_ORIGIN_PLAN_OLD_TEXT,
    REGION_ORIGIN_OUTLINE,
    REGION_ORIGIN_PLAN_TARGET,
    SOURCE_STATUS_EXISTING,
    PlannerSourceMaterialization,
    SourceRegionPick,
    _parsed_python,
    project_source_regions,
    python_symbol_definitions,
)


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


def _mentions_pick(
    relative_path: str, raw: bytes, old_texts: tuple[str, ...], room: int
) -> SourceRegionPick | None:
    """A large file whose edit is nowhere in it: where it says what ``old`` says.

    The Plan guessed at a file it was not shown.  The lines that use the names
    of its ``old`` texts, then the signatures, let the correction copy instead.
    """

    table = raw.splitlines(keepends=True)
    tree = _parsed_python(relative_path, raw)
    nodes = list(ast.walk(tree)) if tree is not None else []
    prose = {
        number
        for node in nodes
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        for number in range(node.lineno, (node.end_lineno or node.lineno) + 1)
    }
    code = {
        number: set(re.findall(r"[A-Za-z_]\w{2,}", line.decode("utf-8", "replace")))
        for number, line in enumerate(table, 1)
        if number not in prose
    }
    names = {
        name
        for old in old_texts
        for name in re.findall(r"[A-Za-z_]\w{2,}", old)
        if not keyword.iskeyword(name) and name != "self"
    }
    uses = {
        name: [number for number, words in code.items() if name in words]
        for name in names
    }
    # A name the file uses everywhere does not say which place was meant.
    regions = [
        range(max(1, number - 3), min(len(table), number + 3) + 1)
        for _, _, numbers in sorted(
            (len(numbers), name, numbers) for name, numbers in uses.items()
        )
        if 0 < len(numbers) <= 4
        for number in numbers
    ]
    regions += [
        range(node.lineno, max(node.lineno, node.body[0].lineno - 1) + 1)
        for node in sorted(
            (
                node
                for node in nodes
                if isinstance(
                    node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                )
            ),
            key=lambda node: (node.col_offset, node.lineno),
        )
    ]
    shown: set[int] = set()
    for region in regions:
        added = set(region) - shown
        # Each separate region also costs the marker of the lines left out.
        size = sum(len(table[number - 1]) for number in added) + 20
        if added and size <= room:
            room -= size
            shown |= added
    if not shown:
        return None
    return SourceRegionPick(
        path=relative_path,
        label="where the names of the edit are used, and signatures",
        origin=REGION_ORIGIN_OUTLINE,
        lines=tuple(sorted(shown)),
        outline=True,
    )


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


def show_plan_targets(ctx: Any) -> dict[str, Any]:
    """Make the places a rejected Plan meant to change visible to its correction.

    Deterministic: the place is where most of an edit's ``old`` lines are, or
    the whole file when it is small.  A large file that the edit does not match
    anywhere is shown where it uses the same names, with its signatures.
    """

    materialization = getattr(ctx, "planner_source_materialization", None)
    if not isinstance(materialization, PlannerSourceMaterialization):
        return {"outcome": "no_source_materialization"}
    root = Path(ctx.orchestration_state.project_dir).resolve()
    targets, _ = _plan_mutation_targets(ctx.orchestration_state.plan)
    visible = {
        item.relative_path
        for item in materialization.files
        if item.planning_visible
        and item.status == SOURCE_STATUS_EXISTING
        and not item.truncated
    }
    unseen: dict[str, tuple[bytes, tuple[str, ...]]] = {}
    for target in targets:
        path = target.path.value
        if "replace_in_file" in target.operation_names and path not in visible:
            raw = _read_target(root, path)
            if raw is not None:
                unseen[path] = (raw, target.replace_old_texts)
    # Each edit of the rejected Plan gets a fair part of the visible source.
    edits = sum(len(old_texts) for _, old_texts in unseen.values())
    room = materialization.maximum_total_source_bytes // max(2, edits)
    picks: list[SourceRegionPick] = []
    for path, (raw, old_texts) in unseen.items():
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
        elif not located:
            guess = _mentions_pick(path, raw, old_texts, room)
            located = [guess] if guess else []
        picks.extend(located)
    report: dict[str, Any] = {"targets": sorted(unseen)}
    if not picks:
        report["outcome"] = "nothing_to_show"
        return report
    refit, regions = _refit_visible_materialization(materialization, root, tuple(picks))
    ctx.planner_source_materialization = refit
    report["outcome"] = "target_evidence_visible"
    report["regions"] = regions
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Showing the Plan's targets for its correction",
        details=report,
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
