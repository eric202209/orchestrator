"""Which located regions can be edited, and who may say where they are.

A model names the text it replaces.  Byte offsets, source versions and region
hashes are the Orchestrator's own facts and are never accepted from an answer.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

from app.services.orchestration.planning.semantic_selector_construction import (
    CONSTRUCTED_UNIQUE,
    MaterializedRegionReference,
    SemanticTargetIntent,
    construct_source_region_identity,
)
from app.services.orchestration.planning.source_materialization import (
    HINT_TYPE_EXACT_CALL,
    HINT_TYPE_QUOTED_SNIPPET,
    SOURCE_STATUS_EXISTING,
    SPAN_PRIMARY_TARGET,
    MaterializedSourceSpan,
    PlannerSourceMaterialization,
    current_source_version_identity,
)
from app.services.orchestration.validation.path_authority import (
    EntryType,
    PathAuthorityError,
    CanonicalPath,
    declare,
    observe,
)

FORBIDDEN_PROVIDER_FIELDS = frozenset(
    {
        "target_id",
        "selector",
        "start_byte",
        "end_byte",
        "expected_source_version",
        "selected_region_sha256",
        "derivation_kind",
        "version",
        "hash",
        "offsets",
        "region_hash",
        "source_region_identity",
    }
)


def _primary_spans(item: Any) -> tuple[MaterializedSourceSpan, ...]:
    return tuple(
        span
        for span in tuple(getattr(item, "spans", ()) or ())
        if isinstance(span, MaterializedSourceSpan) and span.kind == SPAN_PRIMARY_TARGET
    )


def _record_is_eligible(
    item: Any,
    *,
    workspace_root: Path,
) -> CanonicalPath | None:
    if getattr(item, "status", None) != SOURCE_STATUS_EXISTING:
        return None
    try:
        path = declare(getattr(item, "relative_path", ""))
    except (PathAuthorityError, TypeError, ValueError):
        return None
    if not bool(getattr(item, "expected", False)):
        return None
    if not isinstance(getattr(item, "version_identity", None), str) or not getattr(
        item, "version_identity", ""
    ):
        return None
    if not isinstance(getattr(item, "content_hash", None), str) or not getattr(
        item, "content_hash", ""
    ):
        return None
    if getattr(item, "target_match_count", None) != 1 or not bool(
        getattr(item, "target_included", False)
    ):
        return None
    if getattr(item, "target_region_eligibility_reason", None):
        return None
    if getattr(item, "target_hint_type", None) not in {
        HINT_TYPE_EXACT_CALL,
        HINT_TYPE_QUOTED_SNIPPET,
    }:
        # A definition/symbol is a locator. Current materialization records no
        # structural body end, so it cannot safely become a replacement region.
        return None
    primary_spans = _primary_spans(item)
    if len(primary_spans) > 1:
        return None
    if not primary_spans:
        start_byte = getattr(item, "start_byte", None)
        end_byte = getattr(item, "end_byte", None)
        if (
            not isinstance(start_byte, int)
            or isinstance(start_byte, bool)
            or not isinstance(end_byte, int)
            or isinstance(end_byte, bool)
            or start_byte < 0
            or end_byte <= start_byte
        ):
            return None
    target_start = getattr(item, "target_match_start", None)
    target_end = getattr(item, "target_match_end", None)
    if (
        isinstance(target_start, bool)
        or not isinstance(target_start, int)
        or isinstance(target_end, bool)
        or not isinstance(target_end, int)
        or target_start < 0
        or target_end <= target_start
    ):
        return None
    try:
        observation = observe(workspace_root, path)
    except PathAuthorityError:
        return None
    if (
        observation.symlink_segment
        or not observation.exists
        or observation.entry_type is not EntryType.REGULAR_FILE
    ):
        return None
    return path


def _region_is_current(
    source_materialization: PlannerSourceMaterialization,
    path: CanonicalPath,
    workspace_root: Path,
) -> bool:
    """Whether the located region of ``path`` is still exactly what is shown.

    The region is constructed anew and compared with the file on disk.
    """

    construction = construct_source_region_identity(
        root=workspace_root,
        canonical_path=path,
        semantic_target=SemanticTargetIntent(MaterializedRegionReference()),
        accepted_source_materialization=source_materialization,
        eligible_existing_mutable_paths=(path.value,),
    )
    selector = construction.selector
    if construction.status != CONSTRUCTED_UNIQUE or selector is None:
        return False
    target = workspace_root / path.value
    try:
        source_bytes = target.read_bytes()
    except OSError:
        return False
    if current_source_version_identity(target) != selector.expected_source_version:
        return False
    region = source_bytes[selector.start_byte : selector.end_byte]
    if hashlib.sha256(region).hexdigest() != selector.selected_region_sha256:
        return False
    try:
        return bool(region.decode("utf-8"))
    except UnicodeDecodeError:
        return False


def eligible_replacement_paths(
    source_materialization: PlannerSourceMaterialization,
) -> set[str]:
    """Expected files whose target is located once and is current on disk."""

    root = Path(source_materialization.workspace_identity)
    eligible = set()
    for item in source_materialization.files:
        path = _record_is_eligible(item, workspace_root=root)
        if path is not None and _region_is_current(source_materialization, path, root):
            eligible.add(path.value)
    return eligible


def _nested_keys(value: Any) -> set[str]:
    if isinstance(value, Mapping):
        keys = {str(key) for key in value}
        for nested in value.values():
            keys.update(_nested_keys(nested))
        return keys
    if isinstance(value, (list, tuple)):
        result: set[str] = set()
        for nested in value:
            result.update(_nested_keys(nested))
        return result
    return set()


def provider_selector_problems(plan: Any) -> list[str]:
    """Operations that claim a selector instead of naming the text they replace."""

    problems = []
    for step in plan if isinstance(plan, list) else ():
        operations = step.get("ops") if isinstance(step, Mapping) else None
        for operation in operations if isinstance(operations, list) else ():
            if not isinstance(operation, Mapping):
                continue
            claimed = sorted(_nested_keys(operation) & FORBIDDEN_PROVIDER_FIELDS)
            if claimed:
                problems.append(
                    f"The operation on {operation.get('path') or 'a file'} uses "
                    f"{', '.join(claimed)}, which no operation has. Name the text to "
                    "replace in `old`."
                )
    return problems
