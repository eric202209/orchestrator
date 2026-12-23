from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping

from app.config import settings
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.invocation_provenance import (
    current_invocation_reference,
)
from app.services.orchestration.planning.discovery_contract_capture import (
    DISCOVERY_ACTION_SCHEMA,
    DiscoveryContractCapture,
)
from app.services.orchestration.planning.direct_import_grounding import (
    DirectImportExpansion,
    direct_first_party_imports,
    declared_deletion_importers,
    required_test_importers,
)
from app.services.orchestration.planning.source_materialization import (
    HINT_AUTHORITY_DISCOVERY_QUERY,
    HINT_AUTHORITY_DISCOVERY_OBSERVATION,
    HINT_AUTHORITY_PLANNER_CONTRACT,
    HINT_AUTHORITY_TASK_DESCRIPTION,
    IMPLEMENTATION_SOURCE_EXTENSIONS,
    REGION_ORIGIN_READ_FILE,
    REGION_ORIGIN_SEARCH_HIT,
    SELECTION_SELECTED_REGIONS,
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_NEW,
    TARGET_HINT_ABSENT,
    TARGET_REGION_IDENTIFIER_LOCATOR,
    MAX_STRUCTURAL_OUTLINE_BYTES,
    PlannerSourceMaterialization,
    SourceRegionPick,
    SourceTargetHint,
    _read_source_text,
    _source_line_table,
    acceptance_implementation_imports,
    build_structural_selection_outline,
    extract_source_target_hints,
    python_symbol_definitions,
    _is_test_path as is_test_path,
    implementation_source_paths,
    replacement_target_hints,
    requests_new_implementation,
    requests_unnamed_implementation_change,
)
from app.services.orchestration.planning.repository_orientation import (
    RepositoryOrientation,
    derive_repository_orientation,
    product_path_listing,
    render_repository_orientation,
)
from app.services.workspace.control_state_paths import (
    FAMILY_DISCOVERY_CONTRACT_CAPTURE,
    control_state_family_dir,
)
from app.services.workspace.workspace_paths import (
    HYDRATION_EXCLUDED_NAMES,
    is_hydration_excluded_path,
)
from app.task_intent import (
    TaskIntentMode,
    normalize_task_intent,
)

MAX_DISCOVERY_QUERY_CHARS = 256
MAX_DISCOVERY_PATHS = 4
MAX_DISCOVERY_PATH_CHARS = 256
MAX_SEARCH_RESULTS = 20
MAX_OBSERVATION_BYTES = 8192
MAX_FILE_BYTES = 4096
MAX_FILE_LINES = 200
MAX_STRUCTURAL_READ_BYTES = 256 * 1024
MAX_SNIPPET_CHARS = 240
MAX_ORIENTATION_BLOCK_BYTES = 4096
DISCOVERY_PROVIDER_TIMEOUT_SECONDS = 120
DISCOVERY_MAX_OUTPUT_TOKENS = 2048
MAX_DISCOVERY_ACTIONS = 2
MAX_SOURCE_LOCATIONS = 8

DISCOVERY_ADMISSION_SKIPPED = "SKIPPED_SUFFICIENT_GROUNDING"
DISCOVERY_ADMISSION_REQUIRED = "REQUIRED_MISSING_GROUNDING"
# Post-action decisions that are neither "sufficient" nor "act again".
DISCOVERY_ADMISSION_NOT_REQUIRED = "SKIPPED_SOURCE_NOT_REQUIRED"
DISCOVERY_ADMISSION_TERMINAL = "TERMINAL_SOURCE_NOT_ACQUIRED"

OBSERVATION_FAILED = "failed"
DISCOVERY_PATH_MISSING = "discovery_path_missing"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_COMMAND_SYNTAX_RE = re.compile(r"(?:&&|\|\||;|\$\(|`|[<>])")
_SEARCH_LINE_RE = re.compile(r"^(.+?):([0-9]+):(.*)$")
_DISCOVERY_JSON_FENCE_RE = re.compile(
    r"\A```(?P<language>json)?[ \t]*\r?\n" r"(?P<body>.*)\r?\n```[ \t]*\Z",
    re.IGNORECASE | re.DOTALL,
)
_DISCOVERY_POSIX_ABSOLUTE_PATH_RE = re.compile(r"(?<![\w:\\])/(?:[^\s\"'`<>]+)")
_DISCOVERY_WINDOWS_ABSOLUTE_PATH_RE = re.compile(
    r"(?<![\w])[A-Za-z]:[\\/](?:[^\s\"'`<>]+)"
)
_CREATION_REQUEST_RE = re.compile(
    r"\b(?:add|author|create|generate|introduce|new|scaffold|write)\b",
    re.IGNORECASE,
)
_IMPLEMENTATION_FILE_TOKEN_RE = re.compile(
    r"\b[\w./-]+\.(?:py|js|jsx|ts|tsx|css|html)\b", re.IGNORECASE
)


class DiscoveryContractError(ValueError):
    """A bounded discovery failure that must terminate the current attempt."""

    failure_category = "discovery_terminal_failure"
    terminal_failure = True


class DiscoveryUnproductiveError(DiscoveryContractError):
    """A safe action that yielded no observation and may be answered once more.

    Only two failures qualify: a declared relative path that does not exist, and
    a response whose sole defect is its representation.  Every other contract
    error stays terminal.
    """

    def __init__(self, reason: str, *, missing_paths: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.missing_paths = missing_paths
        self.request: DiscoveryRequest | None = None


@dataclass(frozen=True)
class DiscoveryRequest:
    action: str
    query: str | None = None
    paths: tuple[str, ...] = ()
    path: str | None = None


@dataclass(frozen=True)
class SearchHit:
    path: str
    line_number: int
    snippet: str


@dataclass(frozen=True)
class DiscoveryObservation:
    action: str
    status: str
    paths: tuple[str, ...] = ()
    hits: tuple[SearchHit, ...] = ()
    content: str | None = None
    truncated: bool = False
    # Factual, body-free structure derived from the same read-only file
    # descriptor.  It is advisory metadata and never enters source budgets or
    # grants mutation authority.
    structural_outline: str | None = None
    structural_outline_status: str | None = None
    reason: str | None = None
    query: str | None = None
    query_history: tuple[str, ...] = ()
    history: tuple["DiscoveryObservation", ...] = ()
    missing_paths: tuple[str, ...] = ()

    @property
    def has_evidence(self) -> bool:
        items = self.history or (self,)
        return any(
            item.status == "completed"
            and (
                bool(item.hits) if item.action == "search_text" else bool(item.content)
            )
            for item in items
        )

    @property
    def result_count(self) -> int:
        if self.history:
            return sum(item.result_count for item in self.history)
        return (
            len(self.hits)
            if self.action == "search_text"
            else (1 if self.content is not None else 0)
        )

    def materialization_paths(self) -> tuple[str, ...]:
        if self.history:
            return tuple(
                dict.fromkeys(
                    path
                    for item in self.history
                    for path in item.materialization_paths()
                    if path
                )
            )
        values = (
            [hit.path for hit in self.hits]
            if self.action == "search_text"
            else list(self.paths)
        )
        return tuple(dict.fromkeys(value for value in values if value))


def merge_discovery_observations(
    first: DiscoveryObservation, second: DiscoveryObservation
) -> DiscoveryObservation:
    """Reconcile two bounded observations without concatenating source bodies."""

    observations = tuple(item for item in (first, second) if item is not None)
    hits: list[SearchHit] = []
    seen_hits: set[tuple[str, int, str]] = set()
    queries: list[str] = []
    for item in observations:
        queries.extend(item.query_history or ((item.query,) if item.query else ()))
        for hit in item.hits:
            key = (hit.path, hit.line_number, hit.snippet)
            if key not in seen_hits:
                seen_hits.add(key)
                hits.append(hit)
    return DiscoveryObservation(
        action="recovery",
        status=second.status,
        hits=tuple(hits),
        truncated=any(item.truncated for item in observations),
        reason=second.reason,
        query=second.query,
        query_history=tuple(dict.fromkeys(queries)),
        history=observations,
    )


def _unproductive_observation(exc: DiscoveryUnproductiveError) -> DiscoveryObservation:
    """Keep a failed action as an outcome without any evidence.

    Its query never ran, so neither a path nor a query hint may come from it.
    """

    request = exc.request
    return DiscoveryObservation(
        action=request.action if request else "unparsed",
        status=OBSERVATION_FAILED,
        reason=str(exc),
        missing_paths=exc.missing_paths,
    )


def _observation_items(
    observation: DiscoveryObservation,
) -> tuple[DiscoveryObservation, ...]:
    return observation.history or (observation,)


def _observation_query_hints(
    observation: DiscoveryObservation,
) -> tuple[SourceTargetHint, ...]:
    queries = observation.query_history or tuple(
        item.query for item in _observation_items(observation) if item.query
    )
    hints: list[SourceTargetHint] = []
    for query in reversed(tuple(dict.fromkeys(queries))):
        hints.extend(
            replace(hint, authority=HINT_AUTHORITY_DISCOVERY_QUERY)
            for hint in extract_source_target_hints("", observation_text=query)
        )
    return tuple(hints)


def _task_declares_new_implementation_file(prompt: str) -> bool:
    text = str(prompt or "")
    for match in _IMPLEMENTATION_FILE_TOKEN_RE.finditer(text):
        path = match.group(0)
        if is_test_path(path):
            continue
        window = text[max(0, match.start() - 160) : match.end() + 160]
        if _CREATION_REQUEST_RE.search(window):
            return True
    return False


def _observation_is_support_only(observation: DiscoveryObservation) -> bool:
    paths = observation.materialization_paths()
    return bool(paths) and all(
        is_test_path(path) or Path(path).suffix.lower() in {".md", ".rst", ".txt"}
        for path in paths
    )


@dataclass(frozen=True)
class DiscoveryAdmission:
    status: str
    reason: str


def _paths_completely_materialized(
    paths: tuple[str, ...], materialization: PlannerSourceMaterialization
) -> bool:
    records = {
        getattr(item, "relative_path", None): item for item in materialization.files
    }
    for path in paths:
        item = records.get(path)
        if (
            item is None
            or getattr(item, "status", None) != SOURCE_STATUS_EXISTING
            or getattr(item, "content", None) is None
            or bool(getattr(item, "truncated", False))
            or not getattr(item, "version_identity", None)
            or not getattr(item, "content_hash", None)
        ):
            return False
    return True


IMPLEMENTATION_NOT_GROUNDED = "implementation_source_not_grounded"


def assess_discovery_admission(
    *,
    prompt: str,
    planner_contract: Mapping[str, Any] | None,
    materialization: PlannerSourceMaterialization,
    intent_mode: str = TaskIntentMode.DEFAULT.value,
    direct_imports: DirectImportExpansion | None = None,
    acceptance_imports: DirectImportExpansion | None = None,
) -> DiscoveryAdmission:
    """Decide whether current bounded source facts justify one discovery call.

    ``direct_imports`` (Phase 40C-2) lists the direct first-party imports of the
    expected source.  Grounding is not sufficient while one of them is
    unresolved, beyond the bound, or not completely materialized.

    ``acceptance_imports`` (P42-V17-Z) lists the existing implementation the
    required acceptance file exercises, and (P46C-06-R1) any test the Task
    names.  Authorized new paths, or tests and documents alone, do not ground a
    source change while that implementation is beyond the bound or not
    completely materialized.
    """

    if normalize_task_intent(intent_mode) == TaskIntentMode.CREATE_ONLY.value:
        # CREATE_ONLY narrows the legal mutation set; it does not mint any
        # path authority.  Plan validation still rejects edits/deletes of
        # baseline-existing paths and APA still grants only accepted paths.
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "typed_create_only_intent"
        )

    expected = tuple(
        item for item in materialization.files if bool(getattr(item, "expected", False))
    )
    if not expected:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, "no_explicit_source_or_creation_path"
        )

    implementation_incomplete = acceptance_imports is not None and (
        acceptance_imports.exceeded
        or not _paths_completely_materialized(
            acceptance_imports.resolved, materialization
        )
    )
    all_new = all(
        getattr(item, "status", None) == SOURCE_STATUS_NEW
        and bool(getattr(item, "creation_authorized", False))
        for item in expected
    )
    if all_new and implementation_incomplete:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, "acceptance_implementation_not_grounded"
        )
    # P46C-06-R1: a named test or document is not the implementation behind it.
    if (
        acceptance_imports is not None
        and (implementation_incomplete or not acceptance_imports.resolved)
        and not any(
            materialization.file_map()[path].expected
            for path in implementation_source_paths(materialization)
        )
        and requests_unnamed_implementation_change(prompt)
    ):
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, IMPLEMENTATION_NOT_GROUNDED
        )
    if all_new:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "authorized_new_paths_are_grounded"
        )
    if any(
        getattr(item, "status", None) != SOURCE_STATUS_EXISTING for item in expected
    ):
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, "expected_source_status_not_grounded"
        )

    existing = expected
    if any(
        not getattr(item, "version_identity", None)
        or not getattr(item, "content_hash", None)
        or getattr(item, "content", None) is None
        or bool(getattr(item, "truncated", False))
        for item in existing
    ):
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, "current_source_is_missing_or_truncated"
        )

    if direct_imports is not None:
        if direct_imports.exceeded:
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_REQUIRED, "direct_first_party_imports_unbounded"
            )
        if direct_imports.unresolved:
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_REQUIRED, "direct_first_party_import_unresolved"
            )
        if not _paths_completely_materialized(direct_imports.resolved, materialization):
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_REQUIRED,
                "direct_first_party_import_not_grounded",
            )

    hints = replacement_target_hints(prompt, planner_contract=planner_contract)
    if hints:
        from app.services.orchestration.planning.semantic_target_inventory import (
            build_semantic_target_inventory,
        )

        hinted_paths = {hint.target_path for hint in hints if hint.target_path}
        target_records = tuple(
            item
            for item in existing
            if (
                not hinted_paths or getattr(item, "relative_path", None) in hinted_paths
            )
            and (
                getattr(item, "target_hint", None)
                or getattr(item, "target_hint_status", None) != TARGET_HINT_ABSENT
            )
        )
        if not target_records:
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_REQUIRED, "semantic_target_not_materialized"
            )
        inventory = build_semantic_target_inventory(materialization)
        eligible_paths = set(inventory.eligible_existing_mutable_paths)
        for item in target_records:
            if (
                getattr(item, "target_match_count", 0) != 1
                or not bool(getattr(item, "target_included", False))
                or (
                    getattr(item, "relative_path", None) not in eligible_paths
                    # A uniquely located name is grounded; it is only not an
                    # edit target.
                    and getattr(item, "target_region_eligibility_reason", None)
                    != TARGET_REGION_IDENTIFIER_LOCATOR
                )
            ):
                return DiscoveryAdmission(
                    DISCOVERY_ADMISSION_REQUIRED, "semantic_target_is_not_unique"
                )

    return DiscoveryAdmission(
        DISCOVERY_ADMISSION_SKIPPED, "explicit_current_source_is_sufficient"
    )


def _has_search_region(records: Any) -> bool:
    return any(
        getattr(item, "selection_strategy", None) == SELECTION_SELECTED_REGIONS
        and any(
            getattr(span, "origin", None) == REGION_ORIGIN_SEARCH_HIT
            for span in getattr(item, "spans", ()) or ()
        )
        for item in records
    )


def _truncated_read_awaits_region(
    observation: DiscoveryObservation, materialization: Any
) -> bool:
    """A truncated implementation read with no located region and an action left."""

    items = _observation_items(observation)
    return (
        len(items) < MAX_DISCOVERY_ACTIONS
        and any(
            item.action == "read_file"
            and item.truncated
            and bool(item.content)
            and not any(is_test_path(path) for path in item.paths)
            for item in items
        )
        and not _has_search_region(getattr(materialization, "files", ()) or ())
    )


def assess_discovery_recovery_admission(
    *,
    prompt: str,
    observation: DiscoveryObservation,
    materialization: PlannerSourceMaterialization,
    intent_mode: str = TaskIntentMode.DEFAULT.value,
    deterministic_implementation_paths: tuple[str, ...] = (),
    existing_source_available: bool = True,
) -> DiscoveryAdmission:
    """Decide, after any Discovery action, between Planning and more evidence.

    The same decision covers evidence, an empty search, a failed but safe action
    and an explicit stop.  Deterministic materialization and import reuse run
    first.  ``REQUIRED`` means source is still missing: the caller spends the
    remaining action or, when none remains, fails closed.  ``target_included``
    alone is not sufficient.
    """

    if normalize_task_intent(intent_mode) == TaskIntentMode.CREATE_ONLY.value:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "typed_create_only_intent"
        )
    latest = _observation_items(observation)[-1]
    if latest.status == OBSERVATION_FAILED and not latest.missing_paths:
        # An unreadable answer says nothing about the workspace.
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, latest.reason or "discovery_action_failed"
        )
    if not requests_unnamed_implementation_change(
        prompt
    ) and not _truncated_read_awaits_region(observation, materialization):
        # P51-HARNESS-37: a prefix-only read of source the model chose is a
        # fact about the evidence, not about the Task's wording; the remaining
        # bounded action may still reach the unseen region.
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_NOT_REQUIRED,
            "task_does_not_request_implementation_change",
        )

    records = tuple(
        item
        for item in materialization.files
        if (
            getattr(item, "status", None) == SOURCE_STATUS_EXISTING
            and getattr(item, "content", None) is not None
            and not is_test_path(str(getattr(item, "relative_path", "")))
        )
    )
    expected = tuple(
        item for item in materialization.files if bool(getattr(item, "expected", False))
    )
    authorized_new_implementation = any(
        getattr(item, "status", None) == SOURCE_STATUS_NEW
        and bool(getattr(item, "creation_authorized", False))
        and Path(str(getattr(item, "relative_path", ""))).suffix.lower()
        in IMPLEMENTATION_SOURCE_EXTENSIONS
        and not is_test_path(str(getattr(item, "relative_path", "")))
        for item in expected
    )
    existing_expected_implementation = any(
        getattr(item, "status", None) == SOURCE_STATUS_EXISTING
        and Path(str(getattr(item, "relative_path", ""))).suffix.lower()
        in IMPLEMENTATION_SOURCE_EXTENSIONS
        and not is_test_path(str(getattr(item, "relative_path", "")))
        for item in expected
    )
    if authorized_new_implementation and not existing_expected_implementation:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "authorized_creation_path_is_grounded"
        )
    declares_new_file = (
        _task_declares_new_implementation_file(prompt)
        and not existing_expected_implementation
    )
    has_evidence = observation.has_evidence
    if declares_new_file and (
        not has_evidence or _observation_is_support_only(observation)
    ):
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_NOT_REQUIRED,
            "new_implementation_creation_does_not_need_source_recovery",
        )
    if not has_evidence:
        if any(
            Path(item.relative_path).suffix.lower() in IMPLEMENTATION_SOURCE_EXTENSIONS
            for item in records
        ):
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_SKIPPED, "current_source_already_materialized"
            )
        if not existing_source_available:
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_NOT_REQUIRED, "workspace_has_no_recognized_source"
            )
        # "Add X" may extend existing code or be new.  Without a named file it is
        # new only once the model stops or a second completed search is empty.
        if (
            latest.status == "stopped"
            or (observation.history and latest.status == "completed")
        ) and requests_new_implementation(prompt):
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_NOT_REQUIRED,
                "new_implementation_has_no_existing_source",
            )
        if latest.status == "stopped":
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_TERMINAL, "discovery_stopped_without_source"
            )
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_REQUIRED, latest.reason or "discovery_observation_empty"
        )
    read_observations = tuple(
        item
        for item in _observation_items(observation)
        if item.action == "read_file" and bool(item.content)
    )
    if read_observations and records:
        # A prefix-only read is factual evidence, but it is not sufficient
        # source continuity for an implementation change.  Preserve the
        # existing bounded action opportunity so the next action can search
        # for the actual region.  A complete read keeps the CORE-14 fast path.
        if any(item.truncated for item in read_observations):
            has_search_region = _has_search_region(records)
            if (
                not has_search_region
                and len(_observation_items(observation)) < MAX_DISCOVERY_ACTIONS
            ):
                return DiscoveryAdmission(
                    DISCOVERY_ADMISSION_REQUIRED,
                    "truncated_source_observation_requires_region_recovery",
                )
            if not has_search_region:
                return DiscoveryAdmission(
                    DISCOVERY_ADMISSION_SKIPPED,
                    "truncated_source_observation_after_action_bound",
                )
        else:
            return DiscoveryAdmission(
                DISCOVERY_ADMISSION_SKIPPED, "explicit_source_observation_visible"
            )

    semantic_authorities = {
        HINT_AUTHORITY_TASK_DESCRIPTION,
        HINT_AUTHORITY_PLANNER_CONTRACT,
        HINT_AUTHORITY_DISCOVERY_QUERY,
    }
    deterministic_paths = set(deterministic_implementation_paths)
    if any(
        getattr(item, "relative_path", None) in deterministic_paths
        and getattr(item, "content", None) is not None
        for item in records
    ):
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "deterministic_implementation_reused"
        )
    grounded = any(
        bool(getattr(item, "target_hint", None))
        and int(getattr(item, "target_match_count", 0) or 0) > 0
        and bool(getattr(item, "target_included", False))
        and (
            getattr(item, "target_hint_authority", None) in semantic_authorities
            or getattr(item, "target_hint_authority", None)
            == HINT_AUTHORITY_DISCOVERY_OBSERVATION
        )
        for item in records
    ) or any(
        # P47-CORE-14: a visible search-hit region from the shared projection
        # carries the same observation authority as a matched target window.
        getattr(item, "selection_strategy", None) == SELECTION_SELECTED_REGIONS
        and any(
            getattr(span, "origin", None) == REGION_ORIGIN_SEARCH_HIT
            for span in getattr(item, "spans", ()) or ()
        )
        for item in records
    )
    if grounded:
        return DiscoveryAdmission(
            DISCOVERY_ADMISSION_SKIPPED, "implementation_region_grounded"
        )
    return DiscoveryAdmission(DISCOVERY_ADMISSION_REQUIRED, IMPLEMENTATION_NOT_GROUNDED)


def emit_discovery_admission(
    *,
    ctx: Any,
    admission: DiscoveryAdmission,
    emit_phase_event: Callable[..., Any],
    stage: str = "read_only_discovery_admission",
    actions_used: int = 0,
) -> None:
    """Record admission without implying that a provider action occurred."""

    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=f"[ORCHESTRATION] Discovery admission: {admission.status}",
        details={
            "stage": stage,
            "discovery_admission": admission.status,
            "reason": admission.reason,
            "max_discovery_turns": 1,
            "max_discovery_actions": MAX_DISCOVERY_ACTIONS,
            "discovery_turns_used": actions_used,
            "discovery_actions_used": actions_used,
        },
    )


def _existing_source_locations(project_dir: Path) -> tuple[str, ...]:
    """Shallowest listed directories (or root files) holding non-test source."""

    paths, _scope, _reason = product_path_listing(
        project_dir, non_git_workspace_fallback=True
    )
    parents = {
        path.rpartition("/")[0] or path
        for path in paths
        if Path(path).suffix.lower() in IMPLEMENTATION_SOURCE_EXTENSIONS
        and not is_test_path(path)
    }
    return tuple(
        sorted(
            location
            for location in parents
            if not any(str(parent) in parents for parent in Path(location).parents)
        )
    )


_REPRESENTATION_RETRY_CONTEXT = (
    "RECOVERY CONDITION: the previous response was not exactly one bare JSON "
    "object, so no action ran and this action is still available. Return only "
    "the JSON object, without any other text."
)


def _recovery_prompt_context(
    observation: DiscoveryObservation,
    admission: DiscoveryAdmission,
    source_locations: tuple[str, ...] = (),
) -> str:
    if observation.status == OBSERVATION_FAILED and observation.missing_paths:
        condition = (
            "the first action named a path that does not exist, so nothing was read: "
            + ", ".join(observation.missing_paths)
        )
        names = {Path(path).name for path in observation.missing_paths}
        # Same-named directories first; a bounded factual order, not a ranking.
        shown = sorted(
            source_locations, key=lambda value: (Path(value).name not in names, value)
        )[:MAX_SOURCE_LOCATIONS]
        facts = [
            "existing_source_locations (advisory, "
            f"{len(shown)} of {len(source_locations)}): " + ", ".join(shown)
        ]
    elif observation.status == OBSERVATION_FAILED:
        condition = (
            "the first response was not exactly one bare JSON object, so no action "
            "ran. Return only the JSON object, without any other text."
        )
        facts = []
    elif not observation.has_evidence:
        condition = (
            "the first action completed and returned no matches: no searched line "
            "in first_paths matches first_query. This does not show that the "
            "behavior is absent. A name that did not match cannot match in the "
            "same paths with `def` or `class` added. Search different, shorter "
            "words that the source is likely to contain, or read one existing file."
        )
        facts = [
            f"first_query: {observation.query}",
            "first_paths: " + ", ".join(observation.paths),
        ]
    else:
        condition = (
            "the first valid Discovery observation did not establish a semantic "
            "implementation region."
        )
        facts = []
        for item in _observation_items(observation):
            if item.action == "read_file" and item.truncated:
                condition = (
                    "the first action read only the beginning of the file. Later "
                    "code was not seen, so nothing is known to be absent. Reading "
                    "this file again returns the same text; use search_text on its "
                    "path to reach a later region."
                )
            if item.action == "read_file" and item.structural_outline:
                facts.extend(
                    (
                        "bounded_structural_outline (advisory, may be incomplete):",
                        _bounded_text(item.structural_outline, 1200),
                    )
                )
                break
    paths = tuple(
        path
        for path in observation.materialization_paths()
        if path and not Path(path).is_absolute() and ".." not in Path(path).parts
    )[:MAX_DISCOVERY_PATHS]
    lines = [
        f"RECOVERY CONDITION: {condition}",
        f"first_action: {observation.action}",
        f"bounded_reason: {admission.reason}",
        "Use exactly one new bounded read-only action to locate current implementation evidence; do not repeat the same weak observation.",
    ]
    if paths:
        lines.append("already_observed_relative_paths: " + ", ".join(paths))
    # Facts are last: the bound below may shorten them, never the instruction.
    lines.extend(facts)
    return _bounded_text("\n".join(lines), 1800)


def _unshown_test_contract_target(
    project_dir: Path, materialization: PlannerSourceMaterialization
) -> tuple[str, ...]:
    """The one existing source file the project's tests import, if not yet shown.

    The Planning prompt lists the same files as observed test imports. Several targets do not say which one the Task needs, and a Task
    that names its implementation already has its source, so neither adds one.
    The file becomes bounded supporting evidence, never an expected path.
    """

    from app.services.project.source_imports import extract_python_test_contract

    if any(
        item.expected
        and item.status == SOURCE_STATUS_EXISTING
        and not is_test_path(item.relative_path)
        for item in materialization.files
    ):
        return ()
    contract = extract_python_test_contract(project_dir)
    targets = [path for path, _reason in contract.source_targets] if contract else []
    if len(targets) != 1 or contract.missing_source_targets:
        return ()
    shown = {item.relative_path for item in materialization.files if item.content}
    return tuple(path for path in targets if path not in shown)


def prepare_discovery_context(
    *,
    ctx: Any,
    planning_timeout_seconds: int,
    extract_structured_text: Callable[[Any], str],
    planner_service: Any,
    emit_phase_event: Callable[..., Any],
    materialize: Callable[..., Any],
    intent_mode: str = TaskIntentMode.DEFAULT.value,
) -> None:
    """Materialize, then run at most two Discovery actions under one decision.

    Each action ends as evidence, an empty result, a safe failure or a stop, and
    every outcome passes through ``assess_discovery_recovery_admission``.
    Returning means Planning may start; anything else raises.
    """

    def emit_recovery_decision(decision: DiscoveryAdmission, actions_used: int) -> None:
        emit_discovery_admission(
            ctx=ctx,
            admission=decision,
            emit_phase_event=emit_phase_event,
            stage="read_only_discovery_recovery_admission",
            actions_used=actions_used,
        )

    source_cache: dict[str, str] = {}
    materialization = materialize(
        project_dir=Path(ctx.orchestration_state.project_dir),
        task_description=ctx.prompt,
        planner_contract=ctx.planner_contract,
        supporting_paths=(),
        source_cache=source_cache,
    )
    # Phase 40C-2: ground the direct first-party imports of the expected
    # existing source through the same bounded materializer and budgets.
    direct_imports = direct_first_party_imports(
        Path(ctx.orchestration_state.project_dir),
        [
            str(getattr(item, "relative_path", ""))
            for item in materialization.files
            if bool(getattr(item, "expected", False))
            and getattr(item, "status", None) == SOURCE_STATUS_EXISTING
        ],
    )
    if direct_imports.resolved:
        materialization = materialize(
            project_dir=Path(ctx.orchestration_state.project_dir),
            task_description=ctx.prompt,
            planner_contract=ctx.planner_contract,
            supporting_paths=direct_imports.resolved,
            source_cache=source_cache,
        )
    implementation = acceptance_implementation_imports(
        Path(ctx.orchestration_state.project_dir),
        ctx.prompt,
        [
            str(getattr(item, "relative_path", ""))
            for item in materialization.files
            if bool(getattr(item, "expected", False))
            and getattr(item, "status", None) == SOURCE_STATUS_EXISTING
        ],
    )
    admission = assess_discovery_admission(
        prompt=ctx.prompt,
        planner_contract=ctx.planner_contract,
        materialization=materialization,
        intent_mode=intent_mode,
        direct_imports=direct_imports,
        acceptance_imports=implementation,
    )
    emit_discovery_admission(
        ctx=ctx, admission=admission, emit_phase_event=emit_phase_event
    )
    observation_source: Callable[..., Any] | None = None
    final_named_targets: tuple[str, ...] = ()
    if admission.status == DISCOVERY_ADMISSION_REQUIRED:
        project_dir = Path(ctx.orchestration_state.project_dir)
        explicit_paths = tuple(
            str(getattr(item, "relative_path", ""))
            for item in materialization.files
            if bool(getattr(item, "expected", False))
            and getattr(item, "relative_path", None)
        )
        source_locations = _existing_source_locations(project_dir)
        outcomes: list[DiscoveryObservation] = []
        decision = admission
        representation_retry_used = False
        for sequence in range(1, MAX_DISCOVERY_ACTIONS + 1):
            recovery_context = (
                _recovery_prompt_context(outcomes[0], decision, source_locations)
                if outcomes
                else ""
            )
            retry = False
            try:
                while True:
                    try:
                        observation = run_discovery_stage(
                            ctx=ctx,
                            planning_timeout_seconds=planning_timeout_seconds,
                            extract_structured_text=extract_structured_text,
                            planner_service=planner_service,
                            emit_phase_event=emit_phase_event,
                            explicit_paths=explicit_paths,
                            action_sequence=sequence,
                            recovery_context=recovery_context,
                            representation_retry=retry,
                        )
                    except DiscoveryUnproductiveError as exc:
                        # P51-HARNESS-37: an answer whose only defect is its
                        # representation ran no action, so it does not spend
                        # one.  The re-ask is still a budgeted provider request,
                        # allowed once per stage; a second such answer counts.
                        if (
                            representation_retry_used
                            or exc.request is not None
                            or exc.missing_paths
                        ):
                            raise
                        representation_retry_used = retry = True
                        recovery_context = "\n".join(
                            filter(
                                None, (_REPRESENTATION_RETRY_CONTEXT, recovery_context)
                            )
                        )
                        continue
                    break
            except DiscoveryUnproductiveError as exc:
                observation = _unproductive_observation(exc)
            except (DiscoveryContractError, TimeoutError, OSError) as exc:
                emit_recovery_decision(
                    DiscoveryAdmission(
                        DISCOVERY_ADMISSION_TERMINAL,
                        _bounded_text(exc, 500) or type(exc).__name__,
                    ),
                    sequence,
                )
                if outcomes and isinstance(exc, DiscoveryContractError):
                    # Keep type and diagnostics; add what action 1 ended with.
                    exc.args = (f"{exc}; first_action={decision.reason}",)
                raise
            outcomes.append(observation)
            merged = (
                observation
                if sequence == 1
                else merge_discovery_observations(outcomes[0], observation)
            )
            ctx.read_only_observation = merged
            ctx.read_only_observations = tuple(outcomes)
            observation_source = partial(
                materialize_observation_source_context,
                project_dir=project_dir,
                prompt=ctx.prompt,
                planner_contract=ctx.planner_contract,
                observation=merged,
                materialize=materialize,
                source_cache=source_cache,
                implementation_paths=(
                    implementation.resolved
                    if sequence > 1 or admission.reason == IMPLEMENTATION_NOT_GROUNDED
                    else ()
                ),
            )
            materialization = observation_source()
            first_reason = decision.reason
            decision = assess_discovery_recovery_admission(
                prompt=ctx.prompt,
                observation=merged,
                materialization=materialization,
                intent_mode=intent_mode,
                deterministic_implementation_paths=(
                    _observation_imports(project_dir, merged)
                    if any(
                        is_test_path(path) for path in merged.materialization_paths()
                    )
                    else ()
                ),
                existing_source_available=bool(source_locations),
            )
            if sequence == MAX_DISCOVERY_ACTIONS and (
                decision.status == DISCOVERY_ADMISSION_REQUIRED
            ):
                decision = DiscoveryAdmission(
                    DISCOVERY_ADMISSION_TERMINAL, decision.reason
                )
            emit_recovery_decision(decision, sequence)
            if decision.status == DISCOVERY_ADMISSION_TERMINAL:
                if sequence > 1:
                    raise DiscoveryContractError(
                        "discovery_recovery_insufficient: "
                        f"{decision.reason}; first_action={first_reason}"
                    )
                if materialization.available:
                    raise DiscoveryContractError(decision.reason)
                # The Planning-entry owner fails closed and names the paths.
            if decision.status != DISCOVERY_ADMISSION_REQUIRED:
                break
        # P50-CORE-10: a sufficient observation says nothing about a different
        # file that Planning is about to name as its required source target.
        named_targets = _unshown_test_contract_target(project_dir, materialization)
        if decision.status == DISCOVERY_ADMISSION_SKIPPED and named_targets:
            final_named_targets = named_targets
            materialization = observation_source(named_target_paths=named_targets)
        if (
            admission.reason == IMPLEMENTATION_NOT_GROUNDED
            and implementation.resolved
            # A package facade alone shows no implementation.
            and all(
                path.endswith("__init__.py")
                and any(not p.endswith("__init__.py") for p in implementation.resolved)
                for path in implementation_source_paths(materialization)
            )
        ):
            raise DiscoveryContractError("implementation_source_not_established")
    # P51-CORE-02: bounded one-hop supporting source for Planning, added after
    # every Discovery decision so it changes none of them.  R2: the direct
    # importers of an operator-declared deletion target.  R3: the direct
    # first-party imports of a completed implementation read.  P51-CORE-26:
    # when the Task requires test work, the existing tests that directly import
    # that read or the expected source.  Never expected: a Plan edit of one is
    # granted only through ordinary acceptance.
    project_root = Path(ctx.orchestration_state.project_dir)
    deletion_importers = declared_deletion_importers(
        project_root, getattr(getattr(ctx, "task", None), "description", None)
    )
    reads = (
        _completed_implementation_reads(ctx.read_only_observation)
        if observation_source is not None
        else ()
    )
    read_imports = _direct_imports_of(project_root, reads)
    test_importers = required_test_importers(
        project_root,
        ctx.prompt,
        (
            *reads,
            *(
                str(item.relative_path)
                for item in materialization.files
                if bool(getattr(item, "expected", False))
                and getattr(item, "status", None) == SOURCE_STATUS_EXISTING
                and not is_test_path(str(item.relative_path))
            ),
        ),
    )

    def with_additions(paths: tuple[str, ...]) -> Any:
        if observation_source is not None:
            return observation_source(
                named_target_paths=final_named_targets,
                declared_support_paths=paths,
            )
        return materialize(
            project_dir=project_root,
            task_description=ctx.prompt,
            planner_contract=ctx.planner_contract,
            supporting_paths=(*direct_imports.resolved, *paths),
            source_cache=source_cache,
        )

    materialization, supplied, dropped = _admit_supporting_additions(
        materialization,
        (*deletion_importers.resolved, *read_imports, *test_importers),
        with_additions,
    )
    if (
        deletion_importers.resolved
        or deletion_importers.suppressed
        or read_imports
        or test_importers
    ):
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="INFO",
            phase="planning",
            message="[ORCHESTRATION] One-hop supporting source for Planning",
            details={
                "stage": "planning_supporting_import_source",
                "deletion_importers": list(deletion_importers.resolved),
                "deletion_targets_suppressed_by_fanin": list(
                    deletion_importers.suppressed
                ),
                "completed_read_imports": list(read_imports),
                "required_test_importers": list(test_importers),
                "supplied": list(supplied),
                "dropped_to_keep_existing_source": list(dropped),
            },
        )
    ctx.planner_source_materialization = materialization


def _completely_shown(materialization: Any) -> dict[str, Any]:
    """Shown files with their identity and whether they are complete."""

    return {
        item.relative_path: (
            getattr(item, "content_hash", None),
            not getattr(item, "truncated", False),
            len(getattr(item, "content", "") or ""),
        )
        for item in materialization.files
        if getattr(item, "content", None) is not None
    }


def _still_shown(before: tuple[Any, bool, int], after: Any) -> bool:
    if after is None or after[0] != before[0]:
        return False
    return after[1] if before[1] else after[2] >= before[2]


def _completed_implementation_reads(
    observation: DiscoveryObservation | None,
) -> tuple[str, ...]:
    """Paths of completed, untruncated implementation ``read_file`` actions."""

    if observation is None:
        return ()
    return tuple(
        path
        for item in _observation_items(observation)
        if item.action == "read_file"
        and item.status == "completed"
        and item.content
        and not item.truncated
        for path in item.paths
        if not _support_only_path(path)
    )


def _direct_imports_of(project_dir: Path, reads: tuple[str, ...]) -> tuple[str, ...]:
    """Direct first-party imports of completed, untruncated implementation reads.

    P51-CORE-02 (R3): the 40C-2 rule named files already get, through the same
    owner and cap.  One hop; imports are never followed further.
    """

    if not reads:
        return ()
    try:
        return direct_first_party_imports(project_dir, reads).resolved
    except (OSError, TypeError, ValueError):
        return ()


def _admit_supporting_additions(
    materialization: Any,
    candidates: tuple[str, ...],
    materialize_with: Callable[[tuple[str, ...]], Any],
) -> tuple[Any, tuple[str, ...], tuple[str, ...]]:
    """Add supporting paths one at a time, never displacing shown source.

    An addition is kept only when every file the current materialization shows
    completely is still shown completely, with the same content, and the
    addition itself is visible.  The existing budgets decide; nothing is
    re-ranked.  Returns ``(materialization, supplied, dropped)``.
    """

    shown = _completely_shown(materialization)
    supplied: list[str] = []
    dropped: list[str] = []
    for path in dict.fromkeys(candidates):
        if path in shown:
            continue
        trial = materialize_with((*supplied, path))
        trial_shown = _completely_shown(trial)
        visible = any(
            item.relative_path == path and getattr(item, "content", None) is not None
            for item in trial.files
        )
        if visible and all(
            _still_shown(value, trial_shown.get(key)) for key, value in shown.items()
        ):
            supplied.append(path)
            materialization = trial
            shown = trial_shown
        else:
            dropped.append(path)
    return materialization, tuple(supplied), tuple(dropped)


def build_discovery_prompt(
    task_description: str,
    project_context: str = "",
    orientation: RepositoryOrientation | None = None,
    *,
    action_sequence: int = 1,
    recovery_context: str = "",
) -> str:
    task = _bounded_text(task_description, 1800)
    context = _bounded_text(project_context, 700)
    # Project context is advisory and may contain absolute runtime/workspace
    # paths from the workspace-review producer.  Discovery path fields are
    # strictly workspace-relative; redact those incidental locations at the
    # prompt boundary so an untrusted model cannot copy them into an action.
    context = _DISCOVERY_WINDOWS_ABSOLUTE_PATH_RE.sub(
        "<absolute-path-redacted>", context
    )
    context = _DISCOVERY_POSIX_ABSOLUTE_PATH_RE.sub("<absolute-path-redacted>", context)
    # The orientation block carries its own explicit budget so it can never be
    # silently displaced by the 700-char planning-context field.
    orientation_block = _bounded_text(
        render_repository_orientation(orientation), MAX_ORIENTATION_BLOCK_BYTES
    )
    recovery_block = ""
    if action_sequence > 1 or recovery_context:
        bounded_recovery = _bounded_text(recovery_context, 1800)
        bounded_recovery = _DISCOVERY_WINDOWS_ABSOLUTE_PATH_RE.sub(
            "<absolute-path-redacted>", bounded_recovery
        )
        bounded_recovery = _DISCOVERY_POSIX_ABSOLUTE_PATH_RE.sub(
            "<absolute-path-redacted>", bounded_recovery
        )
        recovery_block = (
            f"\nRECOVERY ACTION {action_sequence} OF {MAX_DISCOVERY_ACTIONS}. "
            + (
                "This is the final bounded Discovery opportunity; no further action follows.\n"
                if action_sequence >= MAX_DISCOVERY_ACTIONS
                else "\n"
            )
            + f"{bounded_recovery}"
        )
    return (
        "READ-ONLY DISCOVERY ONLY. Return exactly one JSON object and no prose.\n"
        'Allowed: {"action":"search_text","query":"...","paths":["..."]}, '
        '{"action":"read_file","path":"..."}, or {"action":"stop"}.\n'
        "For search_text, query is a bounded ripgrep-compatible text/regex "
        "pattern; spaces are literal, and use `|` for alternatives when useful.\n"
        'Use relative paths in the admitted workspace; paths:["."] searches the workspace read-only. search_text paths may '
        f"name existing files or directories (at most {MAX_DISCOVERY_PATHS}), "
        "while read_file requires one "
        "existing regular file and returns only its beginning (at most "
        f"{MAX_FILE_BYTES} bytes or {MAX_FILE_LINES} lines). search_text is "
        "case-sensitive and reaches any line. Return no plan, shell "
        "command, mutation, old/new, target ID, selector, offsets, or tests.\n"
        "Path fields must be relative to the admitted workspace root; never "
        "copy an absolute, home-directory, runtime, or project-root path from "
        "context into the action.\n"
        "Choose at most one action; it executes once, then Planning resumes.\n"
        f"TASK:\n{task}\nCURRENT PLANNING CONTEXT:\n{context}"
        + (f"\n{orientation_block}" if orientation_block else "")
        + recovery_block
    )


def _default_discovery_capture_path(ctx: Any) -> Path | None:
    """Resolve one durable, identity-aware capture path for a discovery turn."""

    try:
        location = getattr(ctx, "control_state_location", None)
        session_id = getattr(ctx, "session_id", None)
        task_id = getattr(ctx, "task_id", None)
        task_execution_id = getattr(ctx, "task_execution_id", None)
        if location is None or None in (session_id, task_id, task_execution_id):
            return None
        directory = control_state_family_dir(
            location, FAMILY_DISCOVERY_CONTRACT_CAPTURE
        )
        return directory / (
            f"session_{int(session_id)}_task_{int(task_id)}_"
            f"execution_{int(task_execution_id)}.json"
        )
    except (TypeError, ValueError, OSError):
        # Observability must never change the discovery authority boundary.
        return None


def _not_json_error(text: str) -> DiscoveryContractError:
    """Classify non-JSON output without ever extracting an action from it.

    It is a pure representation failure only for plain prose, or prose around
    exactly one object that would itself pass the complete action contract.
    Anything undecodable, ambiguous or inadmissible stays terminal.
    """

    decoder = json.JSONDecoder()
    objects = 0
    position = text.find("{")
    while position >= 0:
        try:
            payload, end = decoder.raw_decode(text, position)
            parse_discovery_request(json.dumps(payload))
        except (ValueError, RecursionError):
            return DiscoveryContractError("discovery_output_not_json")
        objects += 1
        position = text.find("{", end)
    if objects > 1:
        return DiscoveryContractError("discovery_output_not_json")
    return DiscoveryUnproductiveError("discovery_output_not_json")


def parse_discovery_request(output_text: str) -> DiscoveryRequest:
    text = str(output_text or "").strip()
    if not text:
        raise DiscoveryContractError("discovery_output_empty")
    if text.startswith("```"):
        match = _DISCOVERY_JSON_FENCE_RE.fullmatch(text)
        if match is None:
            raise _not_json_error(text)
        text = match.group("body").strip()
        if not text:
            raise DiscoveryContractError("discovery_output_not_json")
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise _not_json_error(text) from exc
    if not isinstance(payload, dict):
        raise DiscoveryContractError("discovery_output_not_object")

    action = payload.get("action")
    if not isinstance(action, str):
        raise DiscoveryContractError("discovery_action_missing")
    action = action.strip().lower()
    if action == "stop":
        if set(payload) != {"action"}:
            raise DiscoveryContractError("discovery_stop_has_extra_fields")
        return DiscoveryRequest(action=action)
    if action == "search_text":
        if set(payload) != {"action", "query", "paths"}:
            raise DiscoveryContractError("discovery_search_shape_invalid")
        query = _validate_query(payload.get("query"))
        raw_paths = payload.get("paths")
        if not isinstance(raw_paths, list) or not raw_paths:
            raise DiscoveryContractError("discovery_search_paths_invalid")
        if len(raw_paths) > MAX_DISCOVERY_PATHS:
            raise DiscoveryContractError("discovery_search_path_count_exceeded")
        paths = tuple(_validate_search_scope(value) for value in raw_paths)
        if len(set(paths)) != len(paths):
            raise DiscoveryContractError("discovery_search_paths_duplicated")
        return DiscoveryRequest(action=action, query=query, paths=paths)
    if action == "read_file":
        if set(payload) != {"action", "path"}:
            raise DiscoveryContractError("discovery_read_shape_invalid")
        return DiscoveryRequest(
            action=action, path=_validate_declared_path(payload.get("path"))
        )
    raise DiscoveryContractError("discovery_action_unsupported")


def execute_discovery_request(
    project_dir: Path,
    request: DiscoveryRequest,
) -> DiscoveryObservation:
    root = Path(project_dir).resolve()
    if request.action == "stop":
        return DiscoveryObservation("stop", "stopped", reason="provider_stop")
    if request.action == "search_text":
        return _execute_search(root, request)
    if request.action == "read_file":
        return _execute_read_file(root, request)
    raise DiscoveryContractError("discovery_action_unsupported")


def _read_structural_outline(
    descriptor: int, path: str, before: os.stat_result
) -> tuple[str | None, str]:
    """Read bounded Python structure from the already-admitted descriptor."""

    if not path.endswith(".py"):
        return None, "unsupported_language"
    if before.st_size > MAX_STRUCTURAL_READ_BYTES:
        return None, "source_exceeds_structural_read_bound"
    chunks: list[bytes] = []
    total = 0
    while total <= MAX_STRUCTURAL_READ_BYTES:
        part = os.pread(
            descriptor,
            min(64 * 1024, MAX_STRUCTURAL_READ_BYTES + 1 - total),
            total,
        )
        if not part:
            break
        chunks.append(part)
        total += len(part)
        if total > MAX_STRUCTURAL_READ_BYTES:
            return None, "source_exceeds_structural_read_bound"
    after = os.fstat(descriptor)
    if (before.st_dev, before.st_ino, before.st_size) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
    ):
        raise DiscoveryContractError("discovery_source_changed_during_read")
    outline, metadata = build_structural_selection_outline(
        {path: b"".join(chunks)},
        maximum_bytes=MAX_STRUCTURAL_OUTLINE_BYTES,
    )
    if not metadata["symbols_shown"] and metadata["symbols_omitted"] == 0:
        return None, "structural_parse_unavailable"
    return outline, "complete"


def run_discovery_stage(
    *,
    ctx: Any,
    planning_timeout_seconds: int,
    extract_structured_text: Callable[[Any], str],
    planner_service: Any,
    emit_phase_event: Callable[..., Any],
    explicit_paths: tuple[str, ...] = (),
    capture_path: str | Path | None = None,
    action_sequence: int = 1,
    recovery_context: str = "",
    representation_retry: bool = False,
) -> DiscoveryObservation:
    used = int(getattr(ctx, "read_only_discovery_turns_used", 0) or 0)
    retry_used = getattr(ctx, "read_only_discovery_representation_retry", False) is True
    if action_sequence > MAX_DISCOVERY_ACTIONS:
        raise DiscoveryContractError("discovery_action_limit_exceeded")
    if (
        action_sequence == 1
        and getattr(ctx, "read_only_discovery_completed", False)
        and used == 0
    ):
        raise DiscoveryContractError("discovery_turn_already_used")
    if representation_retry:
        # P51-HARNESS-37: the previous answer for this action executed nothing.
        # Ask once more for the same action; one such request per stage.
        if retry_used or action_sequence != used:
            raise DiscoveryContractError("discovery_representation_retry_unavailable")
        ctx.read_only_discovery_representation_retry = True
        retry_used = True
    elif action_sequence != used + 1:
        raise DiscoveryContractError(
            "discovery_turn_already_used"
            if action_sequence <= used
            else "discovery_action_sequence_invalid"
        )
    if action_sequence > 1 and not getattr(ctx, "read_only_discovery_completed", False):
        raise DiscoveryContractError("discovery_recovery_without_first_action")
    if ctx.runtime_service is None:
        raise DiscoveryContractError("read_only_discovery_runtime_unavailable")
    ctx.read_only_discovery_completed = True
    ctx.read_only_discovery_turns_used = action_sequence
    # Each provider request keeps its own capture record.
    capture_sequence = action_sequence + (1 if retry_used else 0)
    orientation = derive_repository_orientation(
        Path(ctx.orchestration_state.project_dir),
        ctx.prompt,
        explicit_paths=explicit_paths,
        include_import_neighbors=True,
        # P42-V17-K: non-Git workspaces get bounded workspace-relative paths.
        non_git_workspace_fallback=True,
    )
    prompt = build_discovery_prompt(
        ctx.prompt,
        ctx.orchestration_state.project_context or "",
        orientation,
        action_sequence=action_sequence,
        recovery_context=recovery_context,
    )
    capture_path = capture_path or _default_discovery_capture_path(ctx)
    invocation_reference = current_invocation_reference()
    invocation_attempt_id = (
        invocation_reference.invocation_attempt_id
        if invocation_reference is not None
        else None
    )
    if capture_path is not None:
        try:
            DiscoveryContractCapture(
                capture_path,
                action_sequence=capture_sequence,
                invocation_id=invocation_attempt_id,
            ).record_discovery_request(
                user_prompt=prompt,
                diagnostic_label="PLANNING_DISCOVERY",
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                task_execution_id=ctx.task_execution_id,
            )
        except (OSError, TypeError, ValueError):
            capture_path = None
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Running one bounded read-only discovery action",
        details={
            "stage": "read_only_discovery",
            "max_discovery_turns": 1,
            "max_discovery_actions": MAX_DISCOVERY_ACTIONS,
            "discovery_action_sequence": action_sequence,
            "representation_retry": representation_retry,
            "prompt_chars": len(prompt),
            **orientation.as_details(),
        },
    )
    discovery_runtime_options: dict[str, Any] = {}
    discovery_invocation_options: RuntimeInvocationOptions | None = None
    # C4's JSON constraint is specific to the active L1 single-model runtime.
    # Legacy multi-model deployments retain their exact discovery wire
    # contract.
    if bool(getattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)):
        discovery_invocation_options = RuntimeInvocationOptions(
            extra_provider_options={"response_format": {"type": "json_object"}},
            response_schema=DISCOVERY_ACTION_SCHEMA,
        )
    # P42-V17-G: Discovery shares the Planning role's bounded generation
    # contract (PHASE34-PGR1) on backends that declare one, with its own output
    # budget: one Discovery action is not a Plan. The Planning response schema
    # and Planning evidence target stay with the Plan invocation.
    from app.services.orchestration.planning.planner import PlannerService

    generation_contract = PlannerService.planning_generation_invocation_options(
        ctx.runtime_service
    )
    if generation_contract is not None:
        discovery_invocation_options = replace(
            discovery_invocation_options or RuntimeInvocationOptions(),
            reasoning_enabled=generation_contract.reasoning_enabled,
            max_output_tokens=DISCOVERY_MAX_OUTPUT_TOKENS,
        )
    if discovery_invocation_options is not None:
        discovery_runtime_options["invocation_options"] = discovery_invocation_options
    diagnostic_metadata = {
        "session_id": ctx.session_id,
        "task_id": ctx.task_id,
        "task_execution_id": ctx.task_execution_id,
        "stage": "read_only_discovery",
        "response_mode": "structured_json",
        "max_discovery_turns": 1,
        "max_discovery_actions": MAX_DISCOVERY_ACTIONS,
        "discovery_action_sequence": capture_sequence,
        "invocation_attempt_id": invocation_attempt_id,
    }
    if capture_path is not None:
        diagnostic_metadata["discovery_contract_capture_path"] = str(capture_path)
    try:
        result = asyncio.run(
            planner_service._execute_task_with_planning_lock(
                ctx.runtime_service,
                prompt,
                timeout_seconds=min(
                    planning_timeout_seconds, DISCOVERY_PROVIDER_TIMEOUT_SECONDS
                ),
                reuse_task_session=False,
                direct_planning_state={"direct_unavailable": True},
                diagnostic_label="PLANNING_DISCOVERY",
                diagnostic_metadata=diagnostic_metadata,
                **discovery_runtime_options,
            )
        )
    except DiscoveryContractError:
        raise
    except Exception as exc:
        error = DiscoveryContractError(f"discovery_provider_failed: {str(exc)[:500]}")
        diagnostics = getattr(exc, "runtime_diagnostics", None)
        if isinstance(diagnostics, dict):
            error.runtime_diagnostics = diagnostics
        provider_classification = getattr(exc, "provider_failure_classification", None)
        if provider_classification:
            error.provider_failure_classification = provider_classification
        raise error from exc
    if not isinstance(result, dict) or result.get("status") != "completed":
        if capture_path is not None:
            try:
                capture = DiscoveryContractCapture.load(
                    capture_path,
                    action_sequence=capture_sequence,
                    invocation_id=invocation_attempt_id,
                )
                capture.record_runtime_output(result)
            except (OSError, TypeError, ValueError):
                pass
        detail = ""
        if isinstance(result, dict):
            detail = str(
                result.get("error")
                or result.get("failure_category")
                or "discovery_provider_failed"
            )
        else:
            detail = "discovery_provider_result_invalid"
        error = DiscoveryContractError(detail[:500])
        if isinstance(result, dict):
            diagnostics = result.get("runtime_diagnostics")
            if isinstance(diagnostics, dict):
                error.runtime_diagnostics = diagnostics
            provider_classification = result.get("provider_failure_classification")
            if provider_classification:
                error.provider_failure_classification = provider_classification
        raise error
    capture = (
        DiscoveryContractCapture.load(
            capture_path,
            action_sequence=capture_sequence,
            invocation_id=invocation_attempt_id,
        )
        if capture_path is not None
        else None
    )
    try:
        if capture_path is not None:
            capture = DiscoveryContractCapture.load(
                capture_path,
                action_sequence=capture_sequence,
                invocation_id=invocation_attempt_id,
            )
            capture.record_runtime_output(result.get("output"))
        parser_input = discovery_output_text(result, extract_structured_text)
        if capture is not None:
            capture.record_parser_input(parser_input)
        request = parse_discovery_request(parser_input)
    except DiscoveryContractError as exc:
        if capture is not None:
            capture.record_parser_result(success=False, reason=str(exc))
        raise
    except Exception as exc:
        if capture is not None:
            capture.record_error(layer="content_extraction", reason=str(exc))
            capture.record_parser_result(success=False, reason=str(exc))
        raise
    if capture is not None:
        capture.record_parser_result(success=True, action=request.action)
    try:
        observation = execute_discovery_request(
            Path(ctx.orchestration_state.project_dir), request
        )
    except Exception as exc:
        if capture is not None:
            capture.record_action_result(
                validation_pass=True,
                executable=False,
                action=request.action,
                reason=str(exc),
            )
        if isinstance(exc, DiscoveryUnproductiveError):
            exc.request = request
        raise
    if capture is not None:
        capture.record_action_result(
            validation_pass=True,
            executable=True,
            action=request.action,
            reason=observation.reason,
            result_count=observation.result_count,
            truncated=observation.truncated,
        )
    ctx.read_only_observation = observation
    return observation


def fail_closed_discovery(
    *,
    ctx: Any,
    reason: str,
    detail: str,
    aborted_status: Any,
    emit_phase_event: Callable[..., Any],
    finalize_failure: Callable[..., Any],
) -> dict[str, Any]:
    actions_used = int(getattr(ctx, "read_only_discovery_turns_used", 0) or 0)
    ctx.orchestration_state.status = aborted_status
    ctx.orchestration_state.abort_reason = f"{reason}: {detail}"[:1000]
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message="[ORCHESTRATION] Read-only discovery failed closed",
        details={
            "reason": reason,
            "detail": detail[:500],
            "max_discovery_turns": 1,
            "max_discovery_actions": MAX_DISCOVERY_ACTIONS,
            "discovery_actions_used": actions_used,
            "discovery_repair_count": 0,
            "discovery_reflection_count": 0,
        },
    )
    finalize_failure(ctx=ctx, failure_type=reason, failure_reason=detail)
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed("read-only discovery failed closed")
    return {
        "status": "failed",
        "reason": reason,
        "failure_category": "discovery_terminal_failure",
        "terminal_failure": True,
        "discovery_turns_used": actions_used,
        "discovery_actions_used": actions_used,
    }


def _observation_imports(
    project_dir: Path, observation: DiscoveryObservation
) -> tuple[str, ...]:
    """Existing one-hop first-party imports of the observed files."""

    paths = observation.materialization_paths()
    try:
        return direct_first_party_imports(
            project_dir,
            paths,
            include_test_anchors=any(is_test_path(path) for path in paths),
        ).resolved
    except (OSError, TypeError, ValueError):
        return ()


HIT_MARGIN_LINES = 20


def _support_only_path(path: str) -> bool:
    return (
        is_test_path(path)
        or Path(path).suffix.lower() not in IMPLEMENTATION_SOURCE_EXTENSIONS
    )


def observation_region_picks(
    project_dir: Path,
    observation: DiscoveryObservation | None,
    *,
    source_cache: dict[str, str] | None = None,
) -> tuple[SourceRegionPick, ...]:
    """Turn completed observations into model-selected regions (P47-CORE-14).

    Later actions come first.  A search gives one region per enclosing
    function or class (lines around the hit when it is outside any), ordered
    by hits on a definition line, then hits inside a symbol, then other hits,
    then hit count.  Test and non-source hits count only if nothing else hit.
    A read_file gives the lines its bounded body actually covered.
    """

    if observation is None:
        return ()
    root = Path(project_dir).resolve()
    cache = source_cache if source_cache is not None else {}
    tables: dict[str, tuple[bytes, ...] | None] = {}
    definitions: dict[str, dict[str, list[Any]]] = {}

    def table_for(path: str) -> tuple[bytes, ...] | None:
        if path not in tables:
            full = (root / path).resolve()
            try:
                full.relative_to(root)
                text = _read_source_text(full, path, cache) if full.is_file() else None
            except (OSError, ValueError):
                text = None
            tables[path] = _source_line_table(text) if text is not None else None
            definitions[path] = (
                python_symbol_definitions(path, b"".join(tables[path]))
                if tables[path] is not None
                else {}
            )
        return tables[path]

    picks: list[SourceRegionPick] = []
    for item in reversed(_observation_items(observation)):
        if item.status == OBSERVATION_FAILED:
            continue
        if item.action == "read_file" and item.content and item.paths:
            path = item.paths[0]
            table = table_for(path)
            if not table:
                continue
            remaining, count = len(item.content.encode("utf-8")), 0
            for line in table:
                remaining -= len(line)
                if remaining < 0:
                    break
                count += 1
            if count:
                picks.append(
                    SourceRegionPick(
                        path=path,
                        label="read_file",
                        origin=REGION_ORIGIN_READ_FILE,
                        lines=tuple(range(1, count + 1)),
                        support=_support_only_path(path),
                    )
                )
            continue
        if item.action != "search_text" or not item.hits:
            continue
        hits = [hit for hit in item.hits if not _support_only_path(hit.path)] or list(
            item.hits
        )
        groups: dict[tuple[str, str, int], dict[str, Any]] = {}
        for hit in hits:
            table = table_for(hit.path)
            if not table:
                continue
            inner = [
                (region.end_byte - region.start_byte, qualified, region)
                for qualified, regions in definitions[hit.path].items()
                for region in regions
                if region.start_line <= hit.line_number <= region.end_line
            ]
            _, qualified, region = (
                min(inner, key=lambda value: value[0]) if inner else (0, "", None)
            )
            key = (hit.path, qualified, region.start_line if region else 0)
            group = groups.setdefault(
                key, {"region": region, "lines": [], "rank": 1 if region else 2}
            )
            group["lines"].append(hit.line_number)
            if region is not None and re.match(
                rf"\s*(?:async\s+def|def|class)\s+{re.escape(region.name)}\b",
                hit.snippet,
            ):
                group["rank"] = 0
        for (path, qualified, _), group in sorted(
            groups.items(), key=lambda kv: (kv[1]["rank"], -len(kv[1]["lines"]))
        ):
            last = len(tables[path] or ())
            hit_lines = group["lines"]

            def distance(number: int, hit_lines=hit_lines) -> int:
                return min(abs(number - hit) for hit in hit_lines)

            region = group["region"]
            lines = (
                range(region.start_line, region.end_line + 1)
                if region is not None
                else [
                    number
                    for number in range(1, last + 1)
                    if distance(number) <= HIT_MARGIN_LINES
                ]
            )
            picks.append(
                SourceRegionPick(
                    path=path,
                    label=qualified or f"lines around {min(hit_lines)}",
                    origin=REGION_ORIGIN_SEARCH_HIT,
                    lines=tuple(sorted(lines, key=lambda n: (distance(n), n))),
                    support=_support_only_path(path),
                )
            )
    return tuple(dict.fromkeys(picks))


def materialize_observation_source_context(
    *,
    project_dir: Path,
    prompt: str,
    planner_contract: Any,
    observation: DiscoveryObservation,
    materialize: Callable[..., Any],
    source_cache: dict[str, str] | None = None,
    implementation_paths: tuple[str, ...] = (),
    named_target_paths: tuple[str, ...] = (),
    declared_support_paths: tuple[str, ...] = (),
) -> Any:
    query_hints = _observation_query_hints(observation)
    observed_paths = observation.materialization_paths()
    imported_paths: tuple[str, ...] = ()
    searches = tuple(item for item in _observation_items(observation) if item.hits)
    if searches:
        # A valid bounded search can expose tests or a truncated implementation
        # projection while the existing one-hop import owner already knows the
        # first-party source that those files exercise.  Reuse those facts before
        # spending another provider request.  The expansion remains advisory,
        # capped by direct_first_party_imports, and is materialized as supporting
        # evidence only; it never becomes an expected or mutation-authorized path.
        test_anchor_seen = any(is_test_path(path) for path in observed_paths)
        if test_anchor_seen or any(item.truncated for item in searches):
            imported_paths = _observation_imports(project_dir, observation)

    # Higher-confidence existing implementation/import evidence is supplied
    # before lower-priority observed support files.  All paths still share the
    # materializer's existing file and byte budgets.
    paths = (
        *implementation_paths,
        *imported_paths,
        *observed_paths,
        *named_target_paths,
        *declared_support_paths,
    )
    # Only search hits locate a region; a read_file body is unselected source
    # whose literals trivially match that same file. Observed text stays out of
    # the task description so it gains no task, path, or creation authority.
    hints = "\n".join(
        hit.snippet
        for item in _observation_items(observation)
        if item.action == "search_text"
        for hit in item.hits
    )[:2000]
    materialize_kwargs: dict[str, Any] = {
        "task_description": prompt,
        "planner_contract": planner_contract,
        "supporting_paths": paths,
        "source_cache": source_cache,
        "observation_hint_text": hints,
    }
    if query_hints:
        materialize_kwargs["additional_target_hints"] = query_hints
    region_picks = observation_region_picks(
        project_dir, observation, source_cache=source_cache
    )
    if region_picks:
        materialize_kwargs["region_picks"] = region_picks
    return materialize(project_dir, **materialize_kwargs)


def _visible_line_ranges(
    source_materialization: Any, path: str
) -> tuple[tuple[int, int], ...]:
    for item in getattr(source_materialization, "files", ()) or ():
        if (
            getattr(item, "relative_path", None) != path
            or getattr(item, "status", None) != SOURCE_STATUS_EXISTING
            or getattr(item, "content", None) is None
        ):
            continue
        spans = tuple(getattr(item, "spans", ()) or ())
        if spans:
            return tuple((span.start_line, span.end_line) for span in spans)
        if getattr(item, "start_line", None) is not None:
            return ((item.start_line, item.end_line),)
    return ()


def _observation_item_lines(
    item: DiscoveryObservation, source_materialization: Any
) -> list[str]:
    """Render one action.  With the canonical projection, no source bytes.

    P47-CORE-14: source an observation found is shown once, inside CURRENT
    SOURCE MATERIALIZATION, under the visible budget.  The observation keeps
    the action, status, paths, hit locations and whether each is visible.
    """

    lines: list[str] = []
    if item.action == "search_text":
        lines.append(f"result_count: {item.result_count}")
        for hit in item.hits:
            if source_materialization is None:
                lines.append(f"- {hit.path}:{hit.line_number}: {hit.snippet}")
                continue
            visible = any(
                start <= hit.line_number <= end
                for start, end in _visible_line_ranges(source_materialization, hit.path)
            )
            lines.append(
                f"- {hit.path}:{hit.line_number}"
                + (
                    " (shown under CURRENT SOURCE MATERIALIZATION)"
                    if visible
                    else " (source not shown: outside the visible source budget)"
                )
            )
    elif item.action == "read_file" and item.status != OBSERVATION_FAILED:
        for path in item.paths:
            lines.append(f"path: {path}")
        if source_materialization is None:
            lines.append("content:")
            lines.append(item.content or "(empty)")
        else:
            ranges = [
                range_
                for path in item.paths
                for range_ in _visible_line_ranges(source_materialization, path)
            ]
            lines.append(
                "content: shown under CURRENT SOURCE MATERIALIZATION ("
                + ", ".join(f"lines {start}-{end}" for start, end in ranges)
                + ")"
                if ranges
                else "content: not shown (outside the visible source budget)"
            )
        if item.structural_outline:
            lines.append(
                "bounded structural outline (facts only; source body is shown "
                "only under CURRENT SOURCE MATERIALIZATION):"
            )
            lines.extend(item.structural_outline.splitlines())
        elif item.structural_outline_status not in (None, "unsupported_language"):
            lines.append(
                "bounded structural outline unavailable: "
                f"{item.structural_outline_status}"
            )
    return lines


def render_discovery_observation(
    observation: DiscoveryObservation | None,
    source_materialization: Any = None,
) -> str:
    if observation is None:
        return ""
    lines = [
        "## READ-ONLY OBSERVATION",
        "This is bounded, current-workspace evidence from one pre-planning read-only action.",
        "It is advisory context only; current source materialization and all existing validation remain authoritative.",
        f"action: {observation.action}",
        f"status: {observation.status}",
    ]
    if observation.history:
        lines.append(f"action_count: {len(observation.history)}")
        lines.append(
            "The following bounded observations are reconciled evidence; source materialization remains authoritative."
        )
        for sequence, item in enumerate(observation.history, start=1):
            lines.append(f"## DISCOVERY ACTION {sequence}")
            lines.append(f"action: {item.action}")
            lines.append(f"status: {item.status}")
            if item.reason:
                lines.append(f"reason: {item.reason}")
            lines.extend(_observation_item_lines(item, source_materialization))
            if item.truncated:
                lines.append("truncated: true")
        return _bounded_text("\n".join(lines), MAX_OBSERVATION_BYTES)
    if observation.reason:
        lines.append(f"reason: {observation.reason}")
    lines.extend(_observation_item_lines(observation, source_materialization))
    if observation.truncated:
        lines.append("truncated: true")
    return _bounded_text("\n".join(lines), MAX_OBSERVATION_BYTES)


def discovery_output_text(
    result: Any, extract_structured_text: Callable[[Any], str]
) -> str:
    if not isinstance(result, dict):
        raise DiscoveryContractError("discovery_provider_result_invalid")
    raw = result.get("output")
    if isinstance(raw, dict) and "action" in raw:
        return json.dumps(raw, separators=(",", ":"))
    if isinstance(raw, str):
        return raw
    text = extract_structured_text(raw)
    if isinstance(text, str) and text.strip():
        return text
    raise DiscoveryContractError("discovery_provider_output_missing")


def _validate_query(value: Any) -> str:
    if not isinstance(value, str):
        raise DiscoveryContractError("discovery_query_invalid")
    query = value.strip()
    if not query or len(query) > MAX_DISCOVERY_QUERY_CHARS:
        raise DiscoveryContractError("discovery_query_bound_exceeded")
    if _CONTROL_RE.search(query) or _COMMAND_SYNTAX_RE.search(query):
        raise DiscoveryContractError("discovery_query_command_syntax")
    return query


def _validate_declared_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_DISCOVERY_PATH_CHARS:
        raise DiscoveryContractError("discovery_path_bound_exceeded")
    import app.services.orchestration.validation.path_authority as path_authority

    try:
        return path_authority.declare(value).value
    except (path_authority.PathAuthorityError, TypeError, ValueError) as exc:
        raise DiscoveryContractError("discovery_path_unsafe") from exc


def _validate_search_scope(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_DISCOVERY_PATH_CHARS:
        raise DiscoveryContractError("discovery_path_bound_exceeded")
    # A search scope is read-only orientation, never a declared mutation path.
    if value == ".":
        return value
    normalized = value.rstrip("/")
    if not normalized:
        raise DiscoveryContractError("discovery_path_unsafe")
    return _validate_declared_path(normalized)


def _observe_entry(
    root: Path, relative_path: str, *, require_file: bool = False
) -> Any:
    import app.services.orchestration.validation.path_authority as path_authority

    try:
        canonical = path_authority.declare(relative_path)
        evidence = path_authority.observe(root, canonical)
    except path_authority.PathAuthorityError as exc:
        raise DiscoveryContractError("discovery_path_observation_failed") from exc
    if evidence.symlink_segment:
        raise DiscoveryContractError("discovery_path_symlink")
    if evidence.trust_class is not path_authority.TrustClass.PRODUCT:
        raise DiscoveryContractError("discovery_path_excluded")
    if not evidence.exists:
        raise DiscoveryContractError(DISCOVERY_PATH_MISSING)
    if require_file and evidence.entry_type != path_authority.EntryType.REGULAR_FILE:
        raise DiscoveryContractError("discovery_path_not_regular_file")
    if not require_file and evidence.entry_type not in {
        path_authority.EntryType.REGULAR_FILE,
        path_authority.EntryType.DIRECTORY,
    }:
        raise DiscoveryContractError("discovery_scope_not_readable")
    return evidence


def _observe_requested(
    root: Path, paths: tuple[str, ...], *, require_file: bool = False
) -> None:
    """Check every requested path; a refusal outranks a merely missing path."""

    missing: list[str] = []
    for relative_path in paths:
        try:
            _observe_entry(root, relative_path, require_file=require_file)
        except DiscoveryContractError as exc:
            if str(exc) != DISCOVERY_PATH_MISSING:
                raise
            missing.append(relative_path)
    if missing:
        raise DiscoveryUnproductiveError(
            DISCOVERY_PATH_MISSING, missing_paths=tuple(missing)
        )


def _execute_search(root: Path, request: DiscoveryRequest) -> DiscoveryObservation:
    assert request.query is not None
    _observe_requested(root, tuple(path for path in request.paths if path != "."))
    executable = shutil.which("rg")
    if executable is None:
        raise DiscoveryContractError("discovery_search_execution_failed")
    argv = [
        executable,
        "-n",
        "--no-heading",
        "--with-filename",
        "--color",
        "never",
        "--max-count",
        str(MAX_SEARCH_RESULTS),
        "--max-columns",
        str(MAX_SNIPPET_CHARS),
        "--max-columns-preview",
        "--sort",
        "path",
        *(
            item
            for name in sorted(HYDRATION_EXCLUDED_NAMES)
            for item in ("--glob", f"!**/{name}", "--glob", f"!**/{name}/**")
        ),
        "--",
        request.query,
        *request.paths,
    ]
    try:
        completed = subprocess.run(
            argv,
            cwd=str(root),
            capture_output=True,
            shell=False,
            timeout=settings.READ_ONLY_INSPECTION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DiscoveryContractError("discovery_search_execution_failed") from exc
    if completed.returncode not in (0, 1):
        raise DiscoveryContractError("discovery_search_failed")
    raw = bytes(completed.stdout or b"")
    truncated = len(raw) > MAX_OBSERVATION_BYTES
    text = raw[:MAX_OBSERVATION_BYTES].decode("utf-8", errors="replace")
    hits: list[SearchHit] = []
    for line in text.splitlines():
        match = _SEARCH_LINE_RE.match(line)
        if not match:
            if line.strip():
                raise DiscoveryContractError("discovery_search_output_invalid")
            continue
        relative_path, raw_line_number, snippet = match.groups()
        # rg prefixes root-scope hits with ./; only its output is normalized.
        if "." in request.paths and relative_path.startswith("./"):
            relative_path = relative_path[2:]
        normalized_path = _validate_declared_path(relative_path)
        _observe_entry(root, normalized_path, require_file=True)
        try:
            line_number = int(raw_line_number)
        except ValueError as exc:
            raise DiscoveryContractError("discovery_search_line_invalid") from exc
        if line_number < 1:
            raise DiscoveryContractError("discovery_search_line_invalid")
        hits.append(
            SearchHit(
                path=normalized_path,
                line_number=line_number,
                snippet=_bounded_text(snippet, MAX_SNIPPET_CHARS),
            )
        )
        if len(hits) >= MAX_SEARCH_RESULTS:
            truncated = True
            break
    return DiscoveryObservation(
        action="search_text",
        status="completed",
        paths=tuple(request.paths),
        hits=tuple(hits),
        truncated=truncated,
        reason="no_matches" if not hits else None,
        query=request.query,
    )


def _execute_read_file(root: Path, request: DiscoveryRequest) -> DiscoveryObservation:
    assert request.path is not None
    _observe_requested(root, (request.path,), require_file=True)
    full_path = root.joinpath(*request.path.split("/"))
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(full_path, flags)
    except OSError as exc:
        raise DiscoveryContractError("discovery_file_open_failed") from exc
    truncated = False
    structural_outline: str | None = None
    structural_outline_status: str | None = None
    try:
        before = os.fstat(descriptor)
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_FILE_BYTES:
            chunk = os.read(descriptor, min(64 * 1024, MAX_FILE_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                truncated = True
                break
        after = os.fstat(descriptor)
        if (before.st_dev, before.st_ino, before.st_size) != (
            after.st_dev,
            after.st_ino,
            before.st_size,
        ):
            raise DiscoveryContractError("discovery_source_changed_during_read")
        structural_outline, structural_outline_status = _read_structural_outline(
            descriptor, request.path, before
        )
    except OSError as exc:
        raise DiscoveryContractError("discovery_file_read_failed") from exc
    finally:
        os.close(descriptor)
    content = b"".join(chunks)[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    lines = content.splitlines(keepends=True)
    if len(lines) > MAX_FILE_LINES:
        content = "".join(lines[:MAX_FILE_LINES])
        truncated = True
    return DiscoveryObservation(
        action="read_file",
        status="completed",
        paths=(request.path,),
        content=content,
        truncated=truncated,
        structural_outline=structural_outline,
        structural_outline_status=structural_outline_status,
    )


def _bounded_text(value: Any, maximum: int) -> str:
    text = str(value or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= maximum:
        return text
    end = maximum
    while end > 0 and (encoded[end] & 0xC0) == 0x80:
        end -= 1
    return encoded[:end].decode("utf-8", errors="ignore")
