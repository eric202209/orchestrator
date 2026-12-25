"""Planning source materialization helpers."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import tokenize
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping

from app.config import settings
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.planner_contract_registry import (
    planner_contract_source_paths,
    planner_contract_test_paths,
)
from app.services.orchestration.planning.repair_faithfulness import (
    extract_required_file_paths,
)

# Source shares one provider request with the instructions and the Task, so its
# budget is what the configured request bound leaves for it: never less than
# the minimum, never more than the maximum.  See ``visible_source_budget``.
MAX_RELEVANT_FILES = 25
MIN_SOURCE_CONTENT_TOTAL_CHARS = 5000
MAX_SOURCE_CONTENT_TOTAL_CHARS = 10_240
# One implementation file may take the whole budget: it is what gets edited.
MAX_IMPLEMENTATION_SOURCE_CHARS = MAX_SOURCE_CONTENT_TOTAL_CHARS
_REQUEST_BYTES_BESIDE_SOURCE = 18_000
# Tests and supporting files are context, not the edited implementation: one of
# them never takes more than this.
MAX_SOURCE_CONTENT_PER_FILE_CHARS = 2000
# Structural facts are advisory metadata, not source material.  They use the
# existing selection-outline bound and never consume the visible source
# budget.
MAX_STRUCTURAL_OUTLINE_BYTES = 4096
# P47-CORE-14: Engine-only evidence that verifies a Plan's mutation target but
# was never shown to the Plan's author has its own bound.  It never consumes
# the model-visible budget above and never counts as seen source.
MAX_HIDDEN_VERIFICATION_SOURCE_BYTES = 5000
_SOURCE_TRUNCATED_MARKER = "... [truncated]"


def visible_source_budget(task_text: str = "") -> int:
    """Source bytes one planning request can carry beside its other parts."""

    room = (
        int(settings.WORKFLOW_BUDGET_MAX_INPUT_BYTES)
        - _REQUEST_BYTES_BESIDE_SOURCE
        - len(str(task_text or "").encode("utf-8"))
    )
    return min(
        MAX_SOURCE_CONTENT_TOTAL_CHARS, max(MIN_SOURCE_CONTENT_TOTAL_CHARS, room)
    )


def _read_source_text(
    path: Path, relative_path: str, cache: dict[str, str]
) -> str | None:
    """Read one already workspace-validated file with the reader's decoding rules."""

    cached = cache.get(relative_path)
    if cached is not None:
        return cached
    try:
        # Keep CRLF/LF bytes stable: semantic target-match offsets are byte
        # coordinates consumed later by the UTF-8 region resolver.
        with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            text = handle.read()
    except OSError:
        return None
    cache[relative_path] = text
    return text


SOURCE_MATERIALIZATION_EXTENSIONS = ".py .js .jsx .ts .tsx .css .html .md".split()
IMPLEMENTATION_SOURCE_EXTENSIONS = ".py .js .jsx .ts .tsx .css .html".split()
SOURCE_MATERIALIZATION_REPAIR_MARKERS = (
    "missing_source_materialization",
    "does not materialize any source changes",
    "no source materialization",
    "plan does not materialize source changes",
    "contextual python control-flow fragments",
    "unsafe_python_append",
    "framework_mismatch",
    "decorators whose root name is undefined",
    "undefined decorator root",
    "undefined_python_test_names",
    "obvious undefined names",
    "placeholder_only_implementation",
    "placeholder or stub implementations",
)

SOURCE_STATUS_EXISTING = "existing_file_with_materialized_source"
SOURCE_STATUS_NEW = "new_file_authorized_for_creation"
SOURCE_STATUS_MISSING = "missing_expected_file"
SOURCE_STATUS_UNREADABLE = "unreadable_or_binary_file"
SOURCE_STATUS_OMITTED = "source_omitted_by_explicit_bound"

SELECTION_FULL_FILE = "full_file"
SELECTION_TARGET_EXACT = "target_centered_exact_match"
SELECTION_TARGET_SYMBOL = "target_centered_symbol_match"
SELECTION_HEAD_FALLBACK = "head_fallback_no_target"
SELECTION_OMITTED_TOTAL_BUDGET = "omitted_total_budget"
SELECTION_NEW_FILE = "new_file_no_source"
SELECTION_TARGET_WITH_STRUCTURAL_HEAD = "target_centered_with_structural_head"
# P47-CORE-14: one or more whole regions the model selected (search-hit
# symbols, a read_file body, or Plan-named target symbols), allocated from the
# shared visible budget by ``project_source_regions``.
SELECTION_SELECTED_REGIONS = "selected_regions"

SPAN_PRIMARY_TARGET = "primary_target_region"
SPAN_STRUCTURAL_HEAD = "structural_head_region"
SPAN_TARGET_MATCH = "target_match_region"
SPAN_SELECTED_REGION = "selected_region"

REGION_ORIGIN_SEARCH_HIT = "discovery_search_hit"
REGION_ORIGIN_READ_FILE = "discovery_read_file"
REGION_ORIGIN_OUTLINE = "definition_signatures"
REGION_ORIGIN_PLAN_TARGET = "plan_target_selection"
REGION_ORIGIN_PLAN_OLD_TEXT = "plan_operation_old_text"

# A second span never adds budget: it is carved out of the same per-file
# allocation, and only enough of it to carry a module head/import region.
_STRUCTURAL_HEAD_BUDGET_BYTES = 600
_STRUCTURAL_HEAD_BUDGET_SHARE = 3
_STRUCTURAL_EDIT_REQUIREMENT_RE = re.compile(
    r"\bimports?\b|\bimported\b|\bimporting\b|\bmodule[-\s]level\b"
    r"|\btop[-\s]level\s+(?:declaration|definition|import)\b",
    re.IGNORECASE,
)

TARGET_HINT_MATCHED = "target_hint_matched"
TARGET_HINT_NOT_FOUND = "target_hint_not_found"
TARGET_HINT_ABSENT = "no_target_hint"

HINT_TYPE_EXACT_CALL = "exact_call"
HINT_TYPE_QUOTED_SNIPPET = "quoted_snippet"
HINT_TYPE_SYMBOL = "symbol"

# A quoted bare name locates source; like a symbol hint it has no replaceable body.
TARGET_REGION_IDENTIFIER_LOCATOR = "identifier_locator"

_EXACT_HINT_TYPES = (HINT_TYPE_EXACT_CALL, HINT_TYPE_QUOTED_SNIPPET)

HINT_AUTHORITY_TASK_DESCRIPTION = "task_description"
HINT_AUTHORITY_PLANNER_CONTRACT = "planner_contract"
# Located by a read-only discovery observation (search hit), never operator input.
HINT_AUTHORITY_DISCOVERY_OBSERVATION = "discovery_observation"
# A bounded search query is retained separately from a snippet-derived locator.
# Both are untrusted discovery evidence; the distinction only lets the exact
# provider-declared query outrank a generic locator copied from an early hit.
HINT_AUTHORITY_DISCOVERY_QUERY = "discovery_query"
# Copied from a candidate Plan only as a bounded source locator.  This is not
# source evidence and never grants mutation authority; post-Plan grounding
# fences and verifies the resulting record independently.
HINT_AUTHORITY_PLAN_OPERATION = "plan_operation"

# Operator/contract hints always outrank observation-located hints.
_HINT_AUTHORITY_RANK = {
    HINT_AUTHORITY_TASK_DESCRIPTION: 0,
    HINT_AUTHORITY_PLANNER_CONTRACT: 0,
    HINT_AUTHORITY_DISCOVERY_OBSERVATION: 1,
    HINT_AUTHORITY_DISCOVERY_QUERY: 1,
    HINT_AUTHORITY_PLAN_OPERATION: 0,
}

_HINT_PROVENANCE_RANK = {
    HINT_AUTHORITY_DISCOVERY_QUERY: 0,
    HINT_AUTHORITY_DISCOVERY_OBSERVATION: 1,
}

# Deterministic hint-type ranking used when several hints match one file.
_HINT_TYPE_RANK = {
    HINT_TYPE_EXACT_CALL: 0,
    HINT_TYPE_QUOTED_SNIPPET: 1,
    HINT_TYPE_SYMBOL: 2,
}

_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4}

_TRUNCATED_PREFIX_MARKER = _SOURCE_TRUNCATED_MARKER + "\n"
_TRUNCATED_SUFFIX_MARKER = "\n" + _SOURCE_TRUNCATED_MARKER

_CREATION_WORD_RE = re.compile(
    r"\b(add|author|create|generate|introduce|new|scaffold|write)\b|\bif\s+needed\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MaterializedSourceSpan:
    """One bounded, prompt-visible byte range of a materialized file."""

    kind: str
    start_byte: int
    end_byte: int
    start_line: int
    end_line: int
    included_source_bytes: int
    # P47-CORE-14: identity of a selected region (symbol or hit label) and the
    # selection that produced it.  Absent for target-centred legacy spans.
    label: str | None = None
    origin: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MaterializedSourceFile:
    """One bounded, provenance-bearing file fact supplied to planning.

    ``start_byte``/``end_byte``/``start_line``/``end_line`` always describe the
    primary target-centred span.  ``spans`` is the complete authority when a
    structural head span is also visible.
    """

    relative_path: str
    workspace_identity: str
    content: str | None
    content_hash: str | None
    version_identity: str | None
    status: str
    truncated: bool
    source_length: int | None
    source_length_chars: int | None
    included_prompt_length: int
    expected: bool = False
    creation_authorized: bool = False
    omission_reason: str | None = None
    priority: str = "P3"
    selection_strategy: str | None = None
    full_source_bytes: int | None = None
    included_source_bytes: int = 0
    start_byte: int | None = None
    end_byte: int | None = None
    start_line: int | None = None
    end_line: int | None = None
    truncated_before: bool = False
    truncated_after: bool = False
    target_hint: str | None = None
    target_hint_type: str | None = None
    target_hint_authority: str | None = None
    target_hint_status: str = TARGET_HINT_ABSENT
    target_match_count: int = 0
    target_match_start: int | None = None
    target_match_end: int | None = None
    target_region_eligibility_reason: str | None = None
    target_included: bool = False
    spans: tuple[MaterializedSourceSpan, ...] = field(default_factory=tuple)
    # PHASE36-MAINT-GR2: False for records added after the Plan that is being
    # validated was produced (post-Plan grounding); its author never saw them.
    planning_visible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlannerSourceMaterialization:
    """Bounded source facts shared by first-pass planning, repair, and validation."""

    workspace_identity: str
    files: tuple[MaterializedSourceFile, ...] = field(default_factory=tuple)
    maximum_files: int = MAX_RELEVANT_FILES
    maximum_bytes_per_file: int = MAX_SOURCE_CONTENT_PER_FILE_CHARS
    maximum_total_source_bytes: int = MAX_SOURCE_CONTENT_TOTAL_CHARS
    materialized_source_bytes: int = 0
    unavailable_reasons: tuple[str, ...] = field(default_factory=tuple)
    # P47-CORE-14: hidden (Engine-only) verification bytes are accounted
    # separately; ``region_report`` is the truthful per-selection outcome of
    # the shared projection (complete, truncated, omitted, displaced).
    hidden_verification_source_bytes: int = 0
    maximum_hidden_verification_source_bytes: int = MAX_HIDDEN_VERIFICATION_SOURCE_BYTES
    region_report: tuple[Mapping[str, Any], ...] = field(default_factory=tuple)

    @property
    def available(self) -> bool:
        return not self.unavailable_reasons

    def file_map(self) -> dict[str, MaterializedSourceFile]:
        return {item.relative_path: item for item in self.files}

    def to_metadata(self) -> dict[str, Any]:
        return {
            "workspace_identity": self.workspace_identity,
            "maximum_files": self.maximum_files,
            "maximum_bytes_per_file": self.maximum_bytes_per_file,
            "maximum_total_source_bytes": self.maximum_total_source_bytes,
            "materialized_source_bytes": self.materialized_source_bytes,
            "hidden_verification_source_bytes": self.hidden_verification_source_bytes,
            "maximum_hidden_verification_source_bytes": (
                self.maximum_hidden_verification_source_bytes
            ),
            "region_report": [dict(item) for item in self.region_report],
            "file_count": len(self.files),
            "expected_file_count": sum(1 for item in self.files if item.expected),
            "materialized_file_count": sum(
                1 for item in self.files if item.status == SOURCE_STATUS_EXISTING
            ),
            "target_materialized_file_count": sum(
                1 for item in self.files if item.target_included
            ),
            "unavailable_reasons": list(self.unavailable_reasons),
            "files": [
                {
                    key: value
                    for key, value in item.to_dict().items()
                    if key != "content"
                }
                for item in self.files
            ],
        }

    def to_prompt_block(
        self,
        *,
        provider_safe: bool = False,
        additional_candidate_paths: Iterable[Any] = (),
    ) -> str:
        return render_planner_source_materialization(
            self,
            provider_safe=provider_safe,
            additional_candidate_paths=additional_candidate_paths,
        )


def observed_candidate_paths(observation: Any) -> tuple[str, ...]:
    """Return only paths from one completed discovery observation."""

    if observation is None or getattr(observation, "status", None) != "completed":
        return ()
    materialization_paths = getattr(observation, "materialization_paths", None)
    if not callable(materialization_paths):
        return ()
    return tuple(dict.fromkeys(str(path) for path in materialization_paths() if path))


def _safe_relative_path(value: Any) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts:
        return ""
    normalized = path.as_posix()
    return normalized if normalized and normalized != "." else ""


def _ordered_unique_paths(values: Iterable[Any]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = _safe_relative_path(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        paths.append(normalized)
    return paths


def _unsafe_requested_paths(values: Iterable[Any]) -> list[str]:
    """Retain invalid requested paths long enough to report fail-closed evidence."""
    unsafe: list[str] = []
    seen: set[str] = set()
    for value in values:
        raw = str(value or "").strip().replace("\\", "/")
        if raw and not _safe_relative_path(raw) and raw not in seen:
            seen.add(raw)
            unsafe.append(raw)
    return unsafe


def _workspace_identity_text(project_dir: Path, workspace_identity: Any = None) -> str:
    if workspace_identity is not None:
        physical_root = getattr(workspace_identity, "physical_runtime_root", None)
        if physical_root:
            return str(Path(physical_root).resolve())
        if isinstance(workspace_identity, str) and workspace_identity.strip():
            return str(Path(workspace_identity).resolve())
    return str(Path(project_dir).resolve())


def current_source_version_identity(path: Path) -> str | None:
    """Return the existing workspace version identity without caching content."""

    try:
        stat = path.stat()
    except OSError:
        return None
    return ":".join(
        str(value)
        for value in (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    )


def _binary_or_unreadable(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            sample = handle.read(4096)
        if b"\x00" in sample:
            return "binary"
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return "binary_or_non_text"
    except OSError:
        return "unreadable"
    return None


@dataclass(frozen=True)
class SourceTargetHint:
    """One bounded, authority-bearing target hint extracted from task input."""

    text: str
    hint_type: str
    authority: str
    target_path: str | None = None
    # True when any occurrence of the literal sits in a preservation clause
    # ("preserve the existing `f(x)` interface").  It still locates context
    # but never becomes a replacement region.
    preservation_reference: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_HINT_PATH_RE = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*/[a-zA-Z_][a-zA-Z0-9_./]*\.[a-zA-Z0-9_]+)\b"
)
_HINT_BACKTICK_RE = re.compile(r"`([^`\n]{2,120})`")
_HINT_QUOTED_RE = re.compile(r"\"([^\"\n]{2,120})\"|'([^'\n]{2,120})'")
_HINT_CALL_RE = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(\s*\))")
_HINT_DEFINITION_RE = re.compile(r"\b(?:def|class|function|method)\s+([A-Za-z_]\w*)")
_HINT_PATH_LIKE_RE = re.compile(r"[/\\]|\.(py|js|jsx|ts|tsx|css|html|md)$")
_CLAUSE_SEPARATORS = (",", ";", "\n")
# Clause scope for preservation detection: separators, sentence ends, and
# contrastive conjunctions.  A dot inside a path or dotted name is not a break.
_PRESERVATION_CLAUSE_BOUNDARY_RE = re.compile(
    r"[,;\n]|[.!?](?=\s|$)|\b(?:and|but|while|whereas)\b", re.IGNORECASE
)
_PRESERVATION_MARKER_RE = re.compile(
    r"\b(?:preserv\w*|keep(?:s|ing)?|kept|retain\w*|maintain\w*|unchanged|intact)\b"
    r"|\b(?:do not|don't|must not|should not|never|without)\s+"
    r"(?:chang\w*|modif\w*|alter\w*|edit\w*|touch\w*|renam\w*|break\w*)\b",
    re.IGNORECASE,
)
_HINT_MINIMUM_LENGTH = 3
_HINT_PATH_ASSOCIATION_WINDOW = 200
_MAXIMUM_TARGET_HINTS = 12

_INDEPENDENT_ACCEPTANCE_HEADING = re.compile(
    r"^\s*independent acceptance contract\s*\(required\)\s*:(.*)$",
    re.IGNORECASE,
)
_SECTION_HEADING = re.compile(r"^[A-Za-z][^`]*:\s*$")
_PYTEST_WORD = re.compile(r"(?<![\w.-])pytest(?![\w./-])")
_TARGET_MODIFICATION_WORD = re.compile(
    r"\b(?:add|change|create|delete|edit|fix|implement|modify|refactor|remove|rewrite|update|write)\b",
    re.IGNORECASE,
)
_NEGATED_TARGET_MODIFICATION = re.compile(
    r"\b(?:do\s+not|don't|must\s+not|should\s+not|never|without)\s+"
    r"(?:\w+\s+){0,2}(?:add|change|create|delete|edit|fix|implement|modify|refactor|remove|rewrite|update|write)\b",
    re.IGNORECASE,
)


_SENTENCE_BOUNDARY = re.compile(r"[.!?:]\s+|[;\n]")
_LIST_ITEM_PREFIX = re.compile(r"\s*(?:[-*]|\d+[.)])\s*[`'\"]?")
_PATH_LIST_CONNECTOR = re.compile(r"(?:[\s,`'\"]|\band\b|\bor\b)*")
_CHANGE_VERBS = (
    r"add|adjust|change|correct|create|delete|edit|ensure|extend|fix|handle"
    r"|implement|improve|modify|move|optimi[sz]e|refactor|remove|rename|repair"
    r"|replace|resolve|rewrite|support|update|write"
)
_REQUIRED_CHANGE = re.compile(rf"\b(?:{_CHANGE_VERBS})\b", re.IGNORECASE)
# Words after which a path illustrates the change instead of receiving it.
_ILLUSTRATION = re.compile(
    r"\b(?:so|becomes?|examples?|such\s+as|instead\s+of)\b", re.IGNORECASE
)
# A directive opens its clause; "a documentation change" is not one.
_DIRECTIVE = r"(?:^\W*|\b(?:and|then|to|please|must|should)\s+|,\s*)(?P<verb>{verbs})\b"
_CHANGE_DIRECTIVE = re.compile(_DIRECTIVE.format(verbs=_CHANGE_VERBS), re.IGNORECASE)
_READ_ONLY_DIRECTIVE = re.compile(
    r"^\W*(?:please\s+)?(?:analy[sz]e|audit|check|describe|document|explain|inspect"
    r"|list|report|review|run|summari[sz]e|verify)\b",
    re.IGNORECASE,
)
_REPAIR_VERBS = frozenset({"correct", "fix", "implement", "repair", "resolve"})
_CREATION_DIRECTIVE = re.compile(
    _DIRECTIVE.format(
        verbs="add|author|build|create|develop|generate|implement|introduce"
        "|scaffold|write"
    ),
    re.IGNORECASE,
)
_NEGATED_CHANGE_CLAUSE = re.compile(
    r"\b(?:do\s+not|don't|must\s+not|should\s+not|never|without)\b[^.;\n]*",
    re.IGNORECASE,
)
_MAKE_PASS = re.compile(
    r"\b(?:make|get|ensure)\b[^\n]*\bpass(?:es|ing)?\b", re.IGNORECASE
)
_FAILING = re.compile(r"\bfail\w*", re.IGNORECASE)
_WRITTEN_FINDINGS = re.compile(
    r"\s+(?:[\w-]+\s+){0,3}(?:report|summary|findings|analysis)\b", re.IGNORECASE
)
# "<verb> the typo in docs/guide.md": the file itself is what changes.  A
# purpose clause ("... so tests/test_x.py passes") ends the object.
_DIRECT_FILE_OBJECT = re.compile(
    r"\s+(?:(?!(?:so|such|until|because|and|then|see|as)\b)[\w'-]+\s+){0,8}"
    r"[`'\"]?(?P<path>[\w./-]+\.[A-Za-z0-9]+)",
    re.IGNORECASE,
)
_DOCUMENT_SUFFIXES = (".md", ".rst", ".txt")
# "Put the explanation in the review report docs/review.md": the Task asks for
# written findings in this document.  Placing anything else ("a link") in a
# file presumes the file exists.
_PLACED_FINDINGS = re.compile(
    r"(?:^\W*|\b(?:and|then|please)\s+|,\s*)(?:put|place|record|save)"
    r"\s+(?:[\w-]+\s+){0,3}(?:analysis|explanation|findings|report|summary)"
    r"\s+(?:in|into|to)\s+(?:(?:an?|the)\s+)?(?:[\w-]+\s+){0,2}"
    r"[`'\"]?(?P<path>[\w./-]+\.[A-Za-z0-9]+)",
    re.IGNORECASE,
)


def _hint_is_usable(text: str) -> bool:
    candidate = text.strip()
    if len(candidate) < _HINT_MINIMUM_LENGTH:
        return False
    if _HINT_PATH_LIKE_RE.search(candidate):
        return False
    # Reject prose: a usable hint must look like code.
    return bool(re.search(r"[(_.\[\]=]", candidate)) and bool(
        re.match(r"^[A-Za-z_]", candidate)
    )


def _clause_span(text: str, position: int) -> tuple[int, int]:
    """Return the clause boundaries containing ``position``.

    A path named in the same clause as a hint is the authoritative association;
    clause separators never appear inside a file path.
    """

    start = max(
        (text.rfind(separator, 0, position) + 1 for separator in _CLAUSE_SEPARATORS),
        default=0,
    )
    ends = [
        index
        for index in (
            text.find(separator, position) for separator in _CLAUSE_SEPARATORS
        )
        if index >= 0
    ]
    return max(start, 0), min(ends) if ends else len(text)


def _in_preservation_clause(body: str, start: int, end: int) -> bool:
    """Whether the clause holding ``body[start:end]`` states a preservation rule.

    Deliberately narrow and fail-closed: any preservation marker in the same
    clause disqualifies the literal as a replacement region, even if the clause
    also asks for a change.  It never qualifies a hint.
    """

    clause_start = 0
    clause_end = len(body)
    for match in _PRESERVATION_CLAUSE_BOUNDARY_RE.finditer(body):
        if match.end() <= start:
            clause_start = match.end()
        elif match.start() >= end:
            clause_end = match.start()
            break
    return bool(_PRESERVATION_MARKER_RE.search(body[clause_start:clause_end]))


def _associated_hint_path(
    path_spans: list[tuple[int, int, str]], position: int, text: str
) -> str | None:
    clause_start, clause_end = _clause_span(text, position)
    in_clause = [
        (start, end, path)
        for start, end, path in path_spans
        if clause_start <= start and end <= clause_end
    ]
    best: tuple[int, str] | None = None
    for start, end, path in in_clause or path_spans:
        if start <= position < end:
            distance = 0
        elif position < start:
            distance = start - position
        else:
            distance = position - end
        if distance > _HINT_PATH_ASSOCIATION_WINDOW:
            continue
        if best is None or distance < best[0]:
            best = (distance, path)
    return best[1] if best else None


def _independent_acceptance_file_paths(task_description: str) -> tuple[str, ...]:
    """Return file paths used by the required acceptance command section."""

    paths: list[str] = []
    current: list[str] | None = None
    for line in str(task_description or "").splitlines():
        heading = _INDEPENDENT_ACCEPTANCE_HEADING.match(line)
        if heading:
            if current is not None:
                current = None
            current = [heading.group(1)]
            continue
        if current is not None and _SECTION_HEADING.match(line):
            current = None
            continue
        if current is not None:
            current.append(line)

    for line in current or ():
        for command in _HINT_BACKTICK_RE.findall(line):
            if not _PYTEST_WORD.search(command):
                continue
            paths.extend(match.group(1) for match in _HINT_PATH_RE.finditer(command))
    return tuple(_ordered_unique_paths(paths))


def _explicitly_requested_for_modification(
    task_description: str, relative_path: str
) -> bool:
    """Keep a path expected when the task explicitly asks to modify it."""

    text = str(task_description or "")
    start = 0
    while True:
        index = text.find(relative_path, start)
        if index < 0:
            return False
        clause_start = max(text.rfind("\n", 0, index), text.rfind(";", 0, index)) + 1
        before_path = text[clause_start:index]
        if _TARGET_MODIFICATION_WORD.search(before_path) and not (
            _NEGATED_TARGET_MODIFICATION.search(before_path[-120:])
        ):
            return True
        start = index + len(relative_path)


def _requires_existing_source(task_description: str, relative_path: str) -> bool:
    """Whether the Task asks to change this path, not merely mentions it.

    The path must be an object of the last change verb before it in its
    sentence, alone or in a list: "Update a/x.py and b/y.py" requires both,
    "Update a/x.py so it matches b/y.py" only the first.
    """

    text = str(task_description or "")
    start = 0
    while True:
        index = text.find(relative_path, start)
        if index < 0:
            return False
        before = _SENTENCE_BOUNDARY.split(text[:index])[-1]
        if _LIST_ITEM_PREFIX.fullmatch(before):
            # "Update:\n- a/x.py\n- b/y.py": the heading governs each item.
            headings = [
                line
                for line in text[:index].splitlines()[:-1]
                if line.rstrip().endswith(":")
            ]
            before = headings[-1] if headings else before
        verbs = list(_REQUIRED_CHANGE.finditer(before))
        if verbs and not _NEGATED_TARGET_MODIFICATION.search(before[-120:]):
            between = before[verbs[-1].end() :]
            first = _HINT_PATH_RE.search(between)
            if not _ILLUSTRATION.search(between) and (
                first is None
                or _PATH_LIST_CONNECTOR.fullmatch(
                    _HINT_PATH_RE.sub("", between[first.start() :])
                )
            ):
                return True
        start = index + len(relative_path)


def requests_unnamed_implementation_change(task_description: str) -> bool:
    """Whether the Task needs source behind the tests and documents it names.

    It does unless every directive is recognizably read-only, test writing, or
    an edit of a named test or document.  The default is deliberate: a misread
    Task then costs one bounded Discovery turn, not a Plan for unseen source.
    """

    from app.services.orchestration.planning.task_bootstrap_contract import (
        explicit_test_writing_requirement,
    )

    self_contained = False
    for sentence in _SENTENCE_BOUNDARY.split(str(task_description or "")):
        text = _NEGATED_CHANGE_CLAUSE.sub(" ", sentence)
        if _MAKE_PASS.search(text):
            return True
        writes_tests = explicit_test_writing_requirement(sentence).required
        self_contained |= writes_tests or bool(_READ_ONLY_DIRECTIVE.search(text))
        for directive in _CHANGE_DIRECTIVE.finditer(text):
            repairs = directive.group("verb").lower() in _REPAIR_VERBS
            if (writes_tests and not repairs) or _WRITTEN_FINDINGS.match(
                text, directive.end()
            ):
                continue
            target = _DIRECT_FILE_OBJECT.match(text, directive.end())
            if target is None or (repairs and _FAILING.search(target.group(0))):
                return True
            path = target.group("path")
            if not (is_test_path(path) or path.endswith(_DOCUMENT_SUFFIXES)):
                return True
            self_contained = True
    return not self_contained


def requests_new_implementation(task_description: str) -> bool:
    """Whether a directive may be met by new source instead of an existing edit.

    A requested test is not an implementation, and a repair directive always
    refers to behavior that already exists.
    """

    from app.services.orchestration.planning.task_bootstrap_contract import (
        explicit_test_writing_requirement,
    )

    creates = False
    for sentence in _SENTENCE_BOUNDARY.split(str(task_description or "")):
        text = _NEGATED_CHANGE_CLAUSE.sub(" ", sentence)
        if any(
            match.group("verb").lower() in _REPAIR_VERBS - {"implement"}
            for match in _CHANGE_DIRECTIVE.finditer(text)
        ):
            return False
        creates |= (
            bool(_CREATION_DIRECTIVE.search(text))
            and not explicit_test_writing_requirement(sentence).required
        )
    return creates


def _acceptance_context_supporting_paths(
    root: Path, task_description: str
) -> tuple[str, ...]:
    """Return acceptance files and their bounded implementation imports."""

    acceptance_paths = _independent_acceptance_file_paths(task_description)
    if not acceptance_paths:
        return ()
    try:
        from app.services.orchestration.planning.direct_import_grounding import (
            direct_first_party_imports,
        )

        expansion = direct_first_party_imports(
            root,
            acceptance_paths,
            include_test_anchors=True,
        )
        return tuple(_ordered_unique_paths([*expansion.resolved, *acceptance_paths]))
    except (OSError, ValueError):
        return acceptance_paths


def acceptance_implementation_imports(
    root: Path, task_description: str, named_paths: Iterable[str] = ()
) -> Any:
    """Return the existing implementation the required acceptance exercises.

    Tests among ``named_paths`` count as acceptance under any heading.  The
    result is the test files' direct first-party non-test imports, plus
    one further hop only through package ``__init__.py`` facades, whose
    re-exports name the implementation modules.  The bound is the existing
    direct-import limit; nothing is materialized and no authority is granted.
    Unresolved names are dropped, because they may be files the task creates.
    """

    from app.services.orchestration.planning.direct_import_grounding import (
        MAX_DIRECT_IMPORT_FILES,
        DirectImportExpansion,
        direct_first_party_imports,
    )

    acceptance_paths = _ordered_unique_paths(
        [
            *_independent_acceptance_file_paths(task_description),
            *(path for path in named_paths if is_test_path(path)),
        ]
    )
    if not acceptance_paths:
        return DirectImportExpansion()
    try:
        first = direct_first_party_imports(
            root, acceptance_paths, include_test_anchors=True
        )
        implementation = [path for path in first.resolved if not is_test_path(path)]
        facades = [path for path in implementation if path.endswith("/__init__.py")]
        second = (
            direct_first_party_imports(root, facades)
            if facades
            else DirectImportExpansion()
        )
    except (OSError, ValueError):
        return DirectImportExpansion(exceeded=True)
    resolved = _ordered_unique_paths([*implementation, *second.resolved])
    return DirectImportExpansion(
        resolved=tuple(resolved[:MAX_DIRECT_IMPORT_FILES]),
        exceeded=(
            first.exceeded or second.exceeded or len(resolved) > MAX_DIRECT_IMPORT_FILES
        ),
    )


def implementation_source_paths(
    materialization: PlannerSourceMaterialization,
) -> list[str]:
    """Non-test source that is materialized or authorized for creation."""

    return [
        item.relative_path
        for item in materialization.files
        if (item.content is not None or item.creation_authorized)
        and Path(item.relative_path).suffix.lower() in IMPLEMENTATION_SOURCE_EXTENSIONS
        and not is_test_path(item.relative_path)
    ]


def is_missing_module_the_tests_import(root: Path, relative_path: str) -> bool:
    """Whether an absent file is a module the project's own tests require."""

    if (root / relative_path).exists():
        return False
    from app.services.project.source_imports import extract_python_test_contract

    contract = extract_python_test_contract(root)
    if contract is None:
        return False
    if relative_path in {path for path, _reason in contract.missing_source_targets}:
        return True
    # The contract reads five test files; a fuller suite cannot clear the path.
    return contract.truncated or len(contract.test_files) >= 5


def extract_source_target_hints(
    task_description: str,
    *,
    planner_contract: Mapping[str, Any] | None = None,
    observation_text: str = "",
    additional_hints: Iterable[SourceTargetHint] = (),
) -> tuple[SourceTargetHint, ...]:
    """Extract bounded, high-confidence target hints from task/evidence input.

    Only code-shaped literals are retained: exact calls, quoted or backticked
    snippets, and explicitly declared definition names.  Ordinary prose words are
    never treated as search terms.  ``observation_text`` is discovered Product
    source; its hints keep ``discovery_observation`` authority and never become
    task or contract authority.  ``additional_hints`` are caller-supplied
    locators and carry no source or mutation authority of their own.
    """

    text = str(task_description or "")
    contract_text = ""
    if isinstance(planner_contract, Mapping):
        for key in ("task_description", "description", "summary", "objective"):
            value = planner_contract.get(key)
            if isinstance(value, str) and value.strip():
                contract_text = value
                break

    hints: list[SourceTargetHint] = []
    seen: set[tuple[str, str]] = set()
    preserved = _preserved_hint_literals(text, contract_text)

    for authority, body in (
        (HINT_AUTHORITY_TASK_DESCRIPTION, text),
        (HINT_AUTHORITY_PLANNER_CONTRACT, contract_text),
        (HINT_AUTHORITY_DISCOVERY_OBSERVATION, str(observation_text or "")),
    ):
        if not body:
            continue
        path_spans = [
            (match.start(1), match.end(1), match.group(1))
            for match in _HINT_PATH_RE.finditer(body)
        ]
        candidates: list[tuple[int, str, str]] = []
        for match in _HINT_BACKTICK_RE.finditer(body):
            candidate = match.group(1).strip()
            hint_type = _literal_hint_type(candidate)
            candidates.append((match.start(1), candidate, hint_type))
        for match in _HINT_QUOTED_RE.finditer(body):
            candidate = (match.group(1) or match.group(2) or "").strip()
            hint_type = _literal_hint_type(candidate)
            candidates.append((match.start(), candidate, hint_type))
        for match in _HINT_CALL_RE.finditer(body):
            # Do not reinterpret ``def foo()`` as the call-shaped literal
            # ``foo()``. A definition remains a locator until a future
            # structural resolver can establish its body boundary.
            prefix = body[max(0, match.start(1) - 24) : match.start(1)]
            if re.search(r"\b(?:def|class|function|method)\s+$", prefix):
                continue
            candidates.append(
                (match.start(1), match.group(1).strip(), HINT_TYPE_EXACT_CALL)
            )
        for match in _HINT_DEFINITION_RE.finditer(body):
            candidates.append(
                (match.start(1), match.group(1).strip(), HINT_TYPE_SYMBOL)
            )

        for position, candidate, hint_type in sorted(candidates, key=lambda x: x[0]):
            if not _hint_is_usable(candidate):
                continue
            key = (candidate, hint_type)
            if key in seen:
                continue
            seen.add(key)
            hints.append(
                SourceTargetHint(
                    text=candidate,
                    hint_type=hint_type,
                    authority=authority,
                    target_path=_associated_hint_path(path_spans, position, body),
                    preservation_reference=candidate in preserved,
                )
            )
            if len(hints) >= _MAXIMUM_TARGET_HINTS:
                return tuple(hints)
    for hint in additional_hints or ():
        if not isinstance(hint, SourceTargetHint):
            continue
        candidate = hint.text.strip()
        if not candidate:
            continue
        key = (candidate, hint.hint_type)
        if key in seen:
            continue
        seen.add(key)
        hints.append(hint)
        if len(hints) >= _MAXIMUM_TARGET_HINTS:
            break
    return tuple(hints)


def _preserved_hint_literals(*bodies: str) -> set[str]:
    """Literals with at least one occurrence inside a preservation clause."""

    preserved: set[str] = set()
    for body in bodies:
        if not body:
            continue
        for regex in (_HINT_BACKTICK_RE, _HINT_QUOTED_RE, _HINT_CALL_RE):
            for match in regex.finditer(body):
                group = next(
                    (
                        index
                        for index in range(1, (regex.groups or 0) + 1)
                        if match.group(index)
                    ),
                    None,
                )
                if group is None:
                    continue
                candidate = match.group(group).strip()
                if candidate and _in_preservation_clause(
                    body, match.start(group), match.end(group)
                ):
                    preserved.add(candidate)
    return preserved


def replacement_target_hints(
    task_description: str,
    *,
    planner_contract: Mapping[str, Any] | None = None,
) -> tuple[SourceTargetHint, ...]:
    """Task hints that may name a replacement region.

    A preservation-only literal is not a target read-only discovery could resolve.
    """

    return tuple(
        hint
        for hint in extract_source_target_hints(
            task_description, planner_contract=planner_contract
        )
        if not hint.preservation_reference
    )


def _literal_hint_type(candidate: str) -> str:
    """Keep a definition locator out of the exact replacement-span families."""

    if re.match(r"^(?:async\s+)?(?:def|class|function|method)\b", candidate):
        return HINT_TYPE_SYMBOL
    return HINT_TYPE_EXACT_CALL if "(" in candidate else HINT_TYPE_QUOTED_SNIPPET


def _line_start_bytes(text: str) -> tuple[int, ...]:
    starts: list[int] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        starts.append(offset)
        offset += len(line.encode("utf-8"))
    if not starts:
        starts.append(0)
    return tuple(starts)


def _text_position_byte_offset(
    text: str, starts: tuple[int, ...], position: tuple[int, int]
) -> int | None:
    line_number, column = position
    lines = text.splitlines(keepends=True)
    if (
        line_number < 1
        or line_number > len(lines)
        or column < 0
        or column > len(lines[line_number - 1])
    ):
        return None
    return starts[line_number - 1] + len(
        lines[line_number - 1][:column].encode("utf-8")
    )


def _python_docstring_spans(
    text: str, starts: tuple[int, ...]
) -> tuple[tuple[int, int, str], ...]:
    tree = ast.parse(text)
    owners: list[tuple[Any, str]] = [(tree, "python_module_docstring")]
    owners.extend(
        (
            node,
            (
                "python_class_docstring"
                if isinstance(node, ast.ClassDef)
                else "python_function_docstring"
            ),
        )
        for node in ast.walk(tree)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    )
    spans: list[tuple[int, int, str]] = []
    for owner, reason in owners:
        body = getattr(owner, "body", ())
        if not body:
            continue
        statement = body[0]
        value = getattr(statement, "value", None)
        if (
            not isinstance(statement, ast.Expr)
            or not isinstance(value, ast.Constant)
            or not isinstance(value.value, str)
        ):
            continue
        start_line = getattr(statement, "lineno", None)
        start_column = getattr(statement, "col_offset", None)
        end_line = getattr(statement, "end_lineno", None)
        end_column = getattr(statement, "end_col_offset", None)
        if (
            not isinstance(start_line, int)
            or not isinstance(start_column, int)
            or not isinstance(end_line, int)
            or not isinstance(end_column, int)
            or start_line < 1
            or end_line < start_line
            or start_line > len(starts)
            or end_line > len(starts)
        ):
            continue
        start = starts[start_line - 1] + start_column
        end = starts[end_line - 1] + end_column
        if end > start:
            spans.append((start, end, reason))
    return tuple(spans)


def _python_target_region_eligibility_reason(
    text: str, start: int, end: int
) -> str | None:
    """Reject comments, docstrings and bare code names; keep string values."""

    starts = _line_start_bytes(text)
    region = text.encode("utf-8")[start:end].decode("utf-8")
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        token_spans: list[tuple[int, int, int]] = []
        for token in tokens:
            if token.type not in {tokenize.COMMENT, tokenize.STRING} and not (
                token.type == tokenize.NAME and region in token.string
            ):
                continue
            token_start = _text_position_byte_offset(text, starts, token.start)
            token_end = _text_position_byte_offset(text, starts, token.end)
            if token_start is not None and token_end is not None:
                token_spans.append((token_start, token_end, token.type))
    except (tokenize.TokenError, ValueError):
        return "python_region_classification_unavailable"

    for token_start, token_end, token_type in token_spans:
        if token_start <= start and end <= token_end:
            if token_type == tokenize.COMMENT:
                return "python_comment"
            if token_type == tokenize.NAME:
                return TARGET_REGION_IDENTIFIER_LOCATOR
    try:
        docstring_spans = _python_docstring_spans(text, starts)
    except (IndentationError, SyntaxError, ValueError):
        for token_start, token_end, token_type in token_spans:
            if (
                token_type == tokenize.STRING
                and token_start <= start
                and end <= token_end
            ):
                return "python_string_region_classification_unavailable"
        return None
    for doc_start, doc_end, reason in docstring_spans:
        if doc_start <= start and end <= doc_end:
            return reason
    return None


def _target_region_eligibility_reason(
    relative_path: str,
    text: str,
    start: int,
    end: int,
    hint_type: str | None,
) -> str | None:
    suffix = Path(relative_path).suffix.lower()
    if suffix == ".py":
        reason = _python_target_region_eligibility_reason(text, start, end)
        # A symbol hint is already refused by type and keeps its own admission.
        if (
            reason == TARGET_REGION_IDENTIFIER_LOCATOR
            and hint_type != HINT_TYPE_QUOTED_SNIPPET
        ):
            return None
        return reason
    if suffix in {".md", ".markdown"} and hint_type == HINT_TYPE_EXACT_CALL:
        return "documentation_prose_materialization"
    if (
        hint_type == HINT_TYPE_QUOTED_SNIPPET
        and text.encode("utf-8")[start:end].decode("utf-8").isidentifier()
    ):
        return TARGET_REGION_IDENTIFIER_LOCATOR
    return None


def _line_spans(encoded: bytes) -> list[tuple[int, int]]:
    """Return (start, end) byte spans for each line, newline included."""

    spans: list[tuple[int, int]] = []
    start = 0
    for index, byte in enumerate(encoded):
        if byte == 0x0A:
            spans.append((start, index + 1))
            start = index + 1
    if start < len(encoded) or not spans:
        spans.append((start, len(encoded)))
    return spans


def _line_index_for_byte(spans: list[tuple[int, int]], position: int) -> int:
    for index, (start, end) in enumerate(spans):
        if start <= position < end:
            return index
    return len(spans) - 1


def _align_forward(encoded: bytes, position: int) -> int:
    """Move a byte offset forward to the next UTF-8 code-point boundary."""

    while 0 < position < len(encoded) and (encoded[position] & 0xC0) == 0x80:
        position += 1
    return position


def _align_backward(encoded: bytes, position: int) -> int:
    """Move a byte offset backward to a UTF-8 code-point boundary."""

    while 0 < position < len(encoded) and (encoded[position] & 0xC0) == 0x80:
        position -= 1
    return position


@dataclass(frozen=True)
class _SelectedRegion:
    start_byte: int
    end_byte: int
    start_line: int
    end_line: int
    truncated_before: bool
    truncated_after: bool
    content: str


def _render_region(
    encoded: bytes,
    spans: list[tuple[int, int]],
    start_byte: int,
    end_byte: int,
) -> _SelectedRegion:
    truncated_before = start_byte > 0
    truncated_after = end_byte < len(encoded)
    body = encoded[start_byte:end_byte].decode("utf-8", errors="ignore")
    content = "".join(
        [
            _TRUNCATED_PREFIX_MARKER if truncated_before else "",
            body,
            _TRUNCATED_SUFFIX_MARKER if truncated_after else "",
        ]
    )
    return _SelectedRegion(
        start_byte=start_byte,
        end_byte=end_byte,
        start_line=_line_index_for_byte(spans, start_byte) + 1,
        end_line=_line_index_for_byte(spans, max(start_byte, end_byte - 1)) + 1,
        truncated_before=truncated_before,
        truncated_after=truncated_after,
        content=content,
    )


def _select_source_region(
    text: str,
    *,
    budget_bytes: int,
    match_span: tuple[int, int] | None,
) -> _SelectedRegion | None:
    """Select a bounded, line-aligned region of ``text`` within ``budget_bytes``.

    When ``match_span`` is supplied the region is centered on that occurrence and
    the occurrence is never cut; otherwise the bounded head of the file is used.
    """

    encoded = text.encode("utf-8")
    spans = _line_spans(encoded)
    if len(encoded) <= budget_bytes:
        return _render_region(encoded, spans, 0, len(encoded))

    marker_reserve = len(_TRUNCATED_PREFIX_MARKER.encode("utf-8")) + len(
        _TRUNCATED_SUFFIX_MARKER.encode("utf-8")
    )
    available = budget_bytes - marker_reserve
    if available <= 0:
        return None

    if match_span is None:
        first_line = last_line = 0
        match_start, match_end = 0, 0
    else:
        match_start, match_end = match_span
        first_line = _line_index_for_byte(spans, match_start)
        last_line = _line_index_for_byte(spans, max(match_start, match_end - 1))

    start_byte = spans[first_line][0]
    end_byte = spans[last_line][1]
    if end_byte - start_byte > available:
        # A single anchoring line exceeds the budget: slice on code-point
        # boundaries around the match itself without cutting it.
        if match_span is None:
            end_byte = _align_backward(encoded, start_byte + available)
            return _render_region(encoded, spans, start_byte, end_byte)
        if match_end - match_start > available:
            return None
        slack = available - (match_end - match_start)
        start_byte = _align_forward(encoded, max(0, match_start - slack // 2))
        end_byte = _align_backward(encoded, min(len(encoded), start_byte + available))
        if end_byte < match_end:
            end_byte = _align_forward(encoded, match_end)
            start_byte = _align_forward(encoded, max(0, end_byte - available))
        return _render_region(encoded, spans, start_byte, end_byte)

    before = first_line - 1
    after = last_line + 1
    while before >= 0 or after < len(spans):
        grew = False
        if after < len(spans):
            candidate = spans[after][1]
            if candidate - start_byte <= available:
                end_byte = candidate
                after += 1
                grew = True
        if before >= 0:
            candidate = spans[before][0]
            if end_byte - candidate <= available:
                start_byte = candidate
                before -= 1
                grew = True
        if not grew:
            break
    return _render_region(encoded, spans, start_byte, end_byte)


def _structural_head_span_requested(
    task_text: str, relative_path: str, *, is_expected: bool
) -> bool:
    """Return whether the task deterministically implies a file-head edit.

    Only an expected editable Python file qualifies, and only when the task
    itself states an import or top-level declaration requirement.  This is a
    task-shape test, never a search term: no prose word is extracted as a hint.
    """

    if not is_expected or not relative_path.endswith(".py"):
        return False
    return bool(_STRUCTURAL_EDIT_REQUIREMENT_RE.search(task_text or ""))


def _select_structural_head_regions(
    text: str,
    *,
    budget_bytes: int,
    primary: _SelectedRegion,
    match_span: tuple[int, int] | None,
) -> tuple[_SelectedRegion, _SelectedRegion] | None:
    """Return a (head, primary) span pair within the same ``budget_bytes``.

    The pair is returned only when both spans fit and stay disjoint; otherwise
    the caller deterministically keeps its single full-budget primary span.
    """

    if not primary.truncated_before:
        return None
    head_budget = min(
        _STRUCTURAL_HEAD_BUDGET_BYTES, budget_bytes // _STRUCTURAL_HEAD_BUDGET_SHARE
    )
    if head_budget <= 0:
        return None
    reduced_primary = _select_source_region(
        text, budget_bytes=budget_bytes - head_budget, match_span=match_span
    )
    head = _select_source_region(text, budget_bytes=head_budget, match_span=None)
    if reduced_primary is None or head is None:
        return None
    if head.end_byte >= reduced_primary.start_byte:
        # The regions would overlap or abut; one contiguous span is correct.
        return None
    return head, reduced_primary


def _compose_span_content(text: str, regions: tuple[_SelectedRegion, ...]) -> str:
    """Render ordered, disjoint regions as one bounded excerpt with elisions."""

    encoded = text.encode("utf-8")
    parts: list[str] = []
    if regions[0].start_byte > 0:
        parts.append(_TRUNCATED_PREFIX_MARKER)
    for index, region in enumerate(regions):
        body = encoded[region.start_byte : region.end_byte].decode(
            "utf-8", errors="ignore"
        )
        parts.append(body)
        if index + 1 < len(regions):
            if not body.endswith("\n"):
                parts.append("\n")
            parts.append(_TRUNCATED_PREFIX_MARKER)
    if regions[-1].end_byte < len(encoded):
        parts.append(_TRUNCATED_SUFFIX_MARKER)
    return "".join(parts)


def _source_spans(
    regions: tuple[_SelectedRegion, ...]
) -> tuple[MaterializedSourceSpan, ...]:
    kinds = (
        (SPAN_STRUCTURAL_HEAD, SPAN_PRIMARY_TARGET)
        if len(regions) > 1
        else (SPAN_PRIMARY_TARGET,)
    )
    return tuple(
        MaterializedSourceSpan(
            kind=kind,
            start_byte=region.start_byte,
            end_byte=region.end_byte,
            start_line=region.start_line,
            end_line=region.end_line,
            included_source_bytes=region.end_byte - region.start_byte,
        )
        for kind, region in zip(kinds, regions)
    )


def _select_hint_for_source(
    hints: tuple[SourceTargetHint, ...], relative_path: str, text: str
) -> tuple[SourceTargetHint, int, int, int] | None:
    """Return the best (hint, match_start, match_end, match_count) for a file."""

    encoded = text.encode("utf-8")
    ranked: list[
        tuple[
            tuple[int, int, int, int, int, int, int],
            SourceTargetHint,
            tuple[int, int],
            int,
        ]
    ] = []
    for index, hint in enumerate(hints):
        needle = hint.text.encode("utf-8")
        if not needle:
            continue
        count = encoded.count(needle)
        start = encoded.find(needle)
        end = start + len(needle)
        if count == 0:
            # ``name()`` in a Task names a function; its definition has parameters.
            definition = _named_definition(hint, relative_path, encoded)
            if definition is None:
                continue
            hint, start, end = definition
            count = 1
        if hint.target_path == relative_path:
            path_rank = 0
        elif not hint.target_path:
            path_rank = 1
        else:
            path_rank = 2
        ranked.append(
            (
                (
                    _HINT_AUTHORITY_RANK.get(hint.authority, 1),
                    int(hint.preservation_reference),
                    path_rank,
                    _HINT_PROVENANCE_RANK.get(hint.authority, 1),
                    _HINT_TYPE_RANK.get(hint.hint_type, 3),
                    count,
                    index,
                ),
                hint,
                (start, end),
                count,
            )
        )
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0])
    _, hint, (start, end), count = ranked[0]
    return hint, start, end, count


def _named_definition(
    hint: SourceTargetHint, relative_path: str, raw: bytes
) -> tuple[SourceTargetHint, int, int] | None:
    """Locate the one definition an empty call such as ``name()`` refers to.

    The result is a symbol hint: it selects what is shown and, like every
    symbol hint, never becomes a replaceable region.
    """

    name = re.sub(r"\(\s*\)$", "", hint.text)
    if hint.hint_type != HINT_TYPE_EXACT_CALL or name == hint.text:
        return None
    try:
        _, lines = resolve_python_symbol(relative_path, raw, name)
    except ValueError:
        return None
    if len(lines) != max(lines) - min(lines) + 1:
        return None
    spans = _line_spans(raw)
    return (
        replace(hint, text=name, hint_type=HINT_TYPE_SYMBOL),
        spans[min(lines) - 1][0],
        spans[max(lines) - 1][1],
    )


# ---------------------------------------------------------------------------
# P47-CORE-14: the one selection-preserving source projection.
#
# A pick is one region the model selected: the symbol around a search hit, the
# body a read_file returned, or a symbol it named for a Plan target.  Picks
# share one visible budget.  Code is only useful whole, so regions are granted
# completely, in pick order, while they fit; a fragment of a further region is
# shown only from what is left.  A selected file that fits is shown completely,
# otherwise with its imports.  A region is never swapped for other source (no
# head fallback): what does not fit is reported as truncated or omitted.  Whole
# lines only; lines two picks share are paid once.
# ---------------------------------------------------------------------------

MAX_SELECTED_REGIONS = MAX_SOURCE_CONTENT_TOTAL_CHARS // _STRUCTURAL_HEAD_BUDGET_BYTES
# Less than this of an incomplete region is noise rather than evidence.
_MIN_FRAGMENT_BYTES = 400
_MAX_EXPORT_BYTES = 1000
_PREFIX_MARKER_BYTES = len(_TRUNCATED_PREFIX_MARKER.encode("utf-8"))
_SUFFIX_MARKER_BYTES = len(_TRUNCATED_SUFFIX_MARKER.encode("utf-8"))
_SOURCE_LINE_RE = re.compile(rb"[^\n]*\n|[^\n]+$")
_OVERLOAD_DECORATOR_RE = re.compile(rb"\s*@(?:[A-Za-z_]\w*\.)?overload\b")


@dataclass(frozen=True)
class SourceRegionPick:
    """One model-selected source region; carries no source or mutation authority."""

    path: str
    label: str
    origin: str
    lines: tuple[int, ...]
    support: bool = False
    # An outline shows signatures only; the rest of its file is not selected.
    outline: bool = False


def _source_line_table(text: str) -> tuple[bytes, ...]:
    return tuple(_SOURCE_LINE_RE.findall(text.encode("utf-8")))


def _parsed_python(path: str, raw: bytes) -> ast.Module | None:
    if not path.endswith((".py", ".pyi")):
        return None
    try:
        return ast.parse(raw.decode("utf-8", errors="replace"))
    except (RecursionError, SyntaxError, ValueError):
        return None


def _import_lines(path: str, raw: bytes) -> tuple[int, ...]:
    """Lines of the module-level imports, which decide what an edit may use."""

    tree = _parsed_python(path, raw)
    return tuple(
        number
        for node in (tree.body if tree else ())
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for number in range(node.lineno, (node.end_lineno or node.lineno) + 1)
    )


def _outline_pick(
    root: Path,
    relative_path: str,
    raw: bytes,
    *,
    task_text: str,
    users: Iterable[str],
) -> SourceRegionPick | None:
    """The parts of an oversized supporting module that a change depends on.

    First its functions that already call something the Task names and the
    module imports: they show how the module uses it.  Then the signatures the
    source already shown (``users``) refers to; without any, all signatures.
    """

    tree = _parsed_python(relative_path, raw)
    if tree is None:
        return None

    def words(text: str) -> set[str]:
        return set(re.findall(r"[A-Za-z_]\w*", text))

    used = {word for text in users for word in words(text)}
    named_imports = words(task_text) & {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    callers: list[tuple[int, ...]] = []
    signatures: dict[bool, list[tuple[int, ...]]] = {True: [], False: []}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        if named_imports and any(
            isinstance(item, ast.Name) and item.id in named_imports
            for item in ast.walk(node)
        ):
            callers.append(tuple(range(start, (node.end_lineno or node.lineno) + 1)))
            continue
        end = max(node.lineno, node.body[0].lineno - 1)
        signatures[node.name in used].append(tuple(range(start, end + 1)))
    table = _source_line_table(raw.decode("utf-8", errors="replace"))
    room = MAX_SOURCE_CONTENT_PER_FILE_CHARS
    lines: list[int] = []
    for region in callers + (signatures[True] or signatures[False]):
        size = _PREFIX_MARKER_BYTES + sum(len(table[n - 1]) for n in region)
        if size <= room:
            room -= size
            lines.extend(region)
    if not lines:
        return None
    return SourceRegionPick(
        path=relative_path,
        label="callers and signatures",
        origin=REGION_ORIGIN_OUTLINE,
        lines=tuple(lines),
        support=True,
        outline=True,
    )


# One helper or example test shown whole; a longer one is shown by signature.
_MAX_TEST_DEFINITION_BYTES = 900


def _is_test_definition(node: ast.stmt) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name.lstrip("_").startswith("test")
    return isinstance(node, ast.ClassDef) and any(
        _is_test_definition(item) for item in node.body
    )


def _definition_lines(node: Any) -> tuple[int, ...]:
    start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
    return tuple(range(start, (node.end_lineno or node.lineno) + 1))


def _helper_regions(node: ast.stmt, table: tuple[bytes, ...]) -> list[tuple[int, ...]]:
    """What a test needs to know to use this definition, without its tests."""

    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return []
    lines = _definition_lines(node)
    is_test = _is_test_definition(node)
    if not isinstance(node, ast.ClassDef) and (
        is_test or ast.unparse(node.body[-1]) == "..."
    ):
        return []
    if not is_test and sum(len(table[n - 1]) for n in lines) <= (
        _MAX_TEST_DEFINITION_BYTES
    ):
        return [lines]
    first = max(node.lineno, node.body[0].lineno - 1)
    header = tuple(range(lines[0], first + 1))
    if not isinstance(node, ast.ClassDef):
        return [header]
    members = [lines for item in node.body for lines in _helper_regions(item, table)]
    # The class of a test is shown with its tests; any other one is only worth
    # its room for what it offers them.
    return [header, *members] if members or is_test else []


def _test_outline_pick(
    relative_path: str,
    raw: bytes,
    *,
    task_text: str,
    names: Collection[str] | None,
    room: int,
) -> SourceRegionPick | None:
    """The parts of an oversized test module that a new test builds on.

    Its imports, helpers and fixtures, then the existing tests closest to the
    Task as examples.  With ``names`` the module only supports other tests:
    just the definitions they use are shown.
    """

    tree = _parsed_python(relative_path, raw)
    if tree is None:
        return None
    table = _source_line_table(raw.decode("utf-8", errors="replace"))
    regions: list[tuple[int, ...]] = []
    if names is None:
        regions = [(number,) for number in _import_lines(relative_path, raw)]
    helpers = [
        node
        for node in tree.body
        if names is None or getattr(node, "name", "") in names
    ]
    if names is not None:
        # A helper class inherits what its bases in the same module offer.
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        for node in helpers:
            helpers.extend(
                classes[item.id]
                for base in getattr(node, "bases", ())
                for item in ast.walk(base)
                if isinstance(item, ast.Name)
                and item.id in classes
                and classes[item.id] not in helpers
            )
    for node in helpers:
        regions.extend(_helper_regions(node, table))
    if names is None:
        words = set(re.findall(r"[A-Za-z]{3,}", task_text.lower()))
        examples = [
            node
            for owner in tree.body
            for node in (owner.body if isinstance(owner, ast.ClassDef) else [owner])
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and _is_test_definition(node)
        ]

        def closeness(node: Any) -> tuple[int, int]:
            lines = _definition_lines(node)
            text = b"".join(table[n - 1] for n in lines).decode("utf-8", "replace")
            shared = words & set(re.findall(r"[A-Za-z]{3,}", text.lower()))
            return -len(shared), len(text)

        regions.extend(
            lines
            for lines in map(_definition_lines, sorted(examples, key=closeness))
            if sum(len(table[n - 1]) for n in lines) <= _MAX_TEST_DEFINITION_BYTES
        )
    shown: set[int] = set()
    for region in regions:
        trial = shown | set(region)
        # Blank lines cost less than the marker for leaving them out.
        for (_, end), (start, _) in pairwise(_line_runs(trial)):
            gap = range(end + 1, start)
            if not any(table[number - 1].strip() for number in gap):
                trial |= set(gap)
        if (
            _projection_cost({relative_path: trial}, {relative_path: table})
            + _PREFIX_MARKER_BYTES
            <= room
        ):
            shown = trial
    if not shown:
        return None
    return SourceRegionPick(
        path=relative_path,
        label="helpers used by the tests" if names else "helpers and example tests",
        origin=REGION_ORIGIN_OUTLINE,
        lines=tuple(sorted(shown)),
        support=True,
        outline=True,
    )


def _test_support_names(
    root: Path, test_paths: Iterable[str], source_cache: dict[str, str]
) -> dict[str, set[str]]:
    """Project modules these tests import helpers from, with the names used.

    Fixtures count too: a test uses one of ``conftest.py`` by parameter name.
    """

    found: dict[str, set[str]] = {}

    def tree_of(path: Path) -> ast.Module | None:
        if not path.is_file() or not path.resolve().is_relative_to(root):
            return None
        relative = path.relative_to(root).as_posix()
        text = _read_source_text(path, relative, source_cache)
        return _parsed_python(relative, (text or "").encode("utf-8"))

    for test_path in test_paths:
        test = root / test_path
        tree = tree_of(test)
        if tree is None:
            continue
        for node in tree.body:
            if not isinstance(node, ast.ImportFrom):
                continue
            parts = [part for part in (node.module or "").split(".") if part]
            bases = [test.parent, root]
            if node.level:
                bases = [test.parents[min(node.level, len(test.parents)) - 1]]
            for base in bases:
                target = base.joinpath(*parts)
                module = next(
                    (
                        item
                        for item in (target.with_suffix(".py"), target / "__init__.py")
                        if parts and item.is_file() or item == target / "__init__.py"
                    ),
                    target,
                )
                if module.is_file() and module.resolve().is_relative_to(root):
                    relative = module.relative_to(root).as_posix()
                    if is_test_path(relative) or test.parent in module.parents:
                        found.setdefault(relative, set()).update(
                            alias.name for alias in node.names
                        )
                    break
        arguments = {
            argument.arg
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for argument in node.args.args
        }
        for directory in test.parents:
            if not directory.is_relative_to(root):
                break
            fixtures = tree_of(directory / "conftest.py")
            names = arguments & {
                getattr(node, "name", "")
                for node in (fixtures.body if fixtures else ())
            }
            if names:
                relative = (directory / "conftest.py").relative_to(root).as_posix()
                found.setdefault(relative, set()).update(names)
    return found


def _package_export_picks(
    root: Path,
    module_paths: Iterable[str],
    source_cache: dict[str, str] | None,
) -> tuple[SourceRegionPick, ...]:
    """Where a package ``__init__`` re-exports names of the selected modules.

    A new definition is only reachable through the package once it is listed
    there, so the change is incomplete without these lines.
    """

    modules: dict[str, set[str]] = {}
    for path in _ordered_unique_paths(module_paths):
        parent, name = Path(path).parent, Path(path).name
        if name.endswith(".py") and name != "__init__.py" and not _support_path(path):
            modules.setdefault((parent / "__init__.py").as_posix(), set()).add(
                name.removesuffix(".py")
            )
    cache = source_cache if source_cache is not None else {}
    picks: list[SourceRegionPick] = []
    for path, stems in modules.items():
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        raw = (_read_source_text(target, path, cache) or "").encode("utf-8")
        tree = _parsed_python(path, raw)
        if tree is None or any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            for node in tree.body
        ):
            continue  # A module of its own; its definitions matter more.
        package = Path(path).parent.name
        imports: list[ast.stmt] = []
        listed: list[ast.stmt] = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                head, _, stem = (node.module or "").rpartition(".")
                if stem in stems and (
                    (node.level == 1 and not head)
                    or (node.level == 0 and head.rpartition(".")[2] == package)
                ):
                    imports.append(node)
            elif isinstance(node, ast.Assign) and any(
                isinstance(item, ast.Name) and item.id == "__all__"
                for item in node.targets
            ):
                listed.append(node)
        table = _source_line_table(raw.decode("utf-8"))
        # Whole when small; a long ``__all__`` is left out before the imports are.
        for nodes in (tree.body, [*imports, *listed], imports) if imports else ():
            lines = [
                number
                for node in nodes
                for number in range(node.lineno, (node.end_lineno or node.lineno) + 1)
            ]
            if nodes is tree.body:
                lines = list(range(1, len(table) + 1))
            if sum(len(table[number - 1]) for number in lines) <= _MAX_EXPORT_BYTES:
                picks.append(
                    SourceRegionPick(
                        path=path,
                        label="package exports",
                        origin=REGION_ORIGIN_OUTLINE,
                        lines=tuple(sorted(lines)),
                        outline=True,
                    )
                )
                break
    return tuple(picks)


def _line_runs(lines: Iterable[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for number in sorted(lines):
        if runs and runs[-1][1] == number - 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return runs


def _projection_cost(
    shown: Mapping[str, set[int]], tables: Mapping[str, tuple[bytes, ...]]
) -> int:
    """Exact rendered bytes of ``_compose_span_content`` for the shown lines."""

    total = 0
    for path, visible in shown.items():
        if not visible:
            continue
        table = tables[path]
        runs = _line_runs(visible)
        total += sum(len(table[number - 1]) for number in visible)
        total += _PREFIX_MARKER_BYTES * (len(runs) - 1)
        total += sum(1 for _, end in runs[:-1] if not table[end - 1].endswith(b"\n"))
        total += _PREFIX_MARKER_BYTES * (runs[0][0] > 1)
        total += _SUFFIX_MARKER_BYTES * (runs[-1][1] < len(table))
    return total


REGION_ORIGIN_TASK_HINT = "task_target_hint"
_AUTHORITATIVE_HINT_MARGIN_LINES = 20


def _with_authoritative_hint_picks(
    root: Path,
    picks: tuple[SourceRegionPick, ...],
    target_hints: Iterable[SourceTargetHint],
    source_cache: dict[str, str] | None,
) -> tuple[SourceRegionPick, ...]:
    """Keep a Task- or contract-named target visible in a model-selected file.

    Before P47-CORE-14 such a hint centred the file's window.  The projection
    keeps that guarantee: the enclosing symbol (or lines around the match) is
    placed ahead of the file's own selections.
    """

    hints = tuple(
        hint
        for hint in target_hints or ()
        if _HINT_AUTHORITY_RANK.get(hint.authority, 1) == 0
    )
    if not hints:
        return picks
    cache = source_cache if source_cache is not None else {}
    result: list[SourceRegionPick] = []
    seen: set[str] = set()
    for pick in picks:
        if pick.path not in seen:
            seen.add(pick.path)
            path = (root / pick.path).resolve()
            text = _read_source_text(path, pick.path, cache) if path.is_file() else None
            selection = (
                _select_hint_for_source(hints, pick.path, text) if text else None
            )
            if selection is not None:
                hint, start, end, _ = selection
                encoded = text.encode("utf-8")
                first = encoded.count(b"\n", 0, start) + 1
                last = encoded.count(b"\n", 0, max(start, end - 1)) + 1
                enclosing = [
                    (region.end_line - region.start_line, region)
                    for regions in python_symbol_definitions(
                        pick.path, encoded
                    ).values()
                    for region in regions
                    if region.start_line <= first and last <= region.end_line
                ]
                if enclosing:
                    region = min(enclosing, key=lambda item: item[0])[1]
                    lines = range(region.start_line, region.end_line + 1)
                else:
                    lines = range(
                        max(1, first - _AUTHORITATIVE_HINT_MARGIN_LINES),
                        last + _AUTHORITATIVE_HINT_MARGIN_LINES + 1,
                    )
                result.append(
                    SourceRegionPick(
                        path=pick.path,
                        label=hint.text[:80],
                        origin=REGION_ORIGIN_TASK_HINT,
                        lines=tuple(sorted(lines, key=lambda n: (abs(n - first), n))),
                        support=pick.support,
                    )
                )
        result.append(pick)
    return tuple(dict.fromkeys(result))


@dataclass(frozen=True, slots=True)
class SymbolRegion:
    """One exact function/class AST region, decorators included."""

    name: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int


def symbol_regions(path: str, raw: bytes) -> tuple[SymbolRegion, ...]:
    """Return exact function/class AST regions, including nested definitions.

    Deterministic and side-effect free: the source is parsed, never imported
    or executed.  Raises ``SyntaxError``/``ValueError`` for unparsable input.
    """

    tree = ast.parse(raw.decode("utf-8", errors="replace"), filename=path)
    offsets = [0]
    offsets.extend(index + 1 for index, byte in enumerate(raw) if byte == 10)

    def _start(line: int) -> int:
        return offsets[line - 1] if 0 < line <= len(offsets) else 0

    def _end(line: int) -> int:
        return offsets[line] if line < len(offsets) else len(raw)

    regions: list[SymbolRegion] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start_line = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        end_line = node.end_lineno or node.lineno
        regions.append(
            SymbolRegion(
                name=node.name,
                kind="class" if isinstance(node, ast.ClassDef) else "function",
                start_line=start_line,
                end_line=end_line,
                start_byte=_start(start_line),
                end_byte=_end(end_line),
            )
        )
    return tuple(
        sorted(regions, key=lambda item: (item.start_byte, item.end_byte, item.name))
    )


def python_symbol_definitions(relative_path: str, raw: bytes) -> dict[str, list[Any]]:
    """Qualified name -> every definition region (typing overloads excluded)."""

    if not str(relative_path).endswith((".py", ".pyi")):
        return {}
    try:
        regions = symbol_regions(relative_path, raw)
    except (RecursionError, SyntaxError, ValueError, TypeError):
        return {}
    definitions: dict[str, list[Any]] = {}
    stack: list[tuple[str, Any]] = []
    for region in sorted(regions, key=lambda item: (item.start_byte, -item.end_byte)):
        while stack and stack[-1][1].end_byte <= region.start_byte:
            stack.pop()
        qualified = ".".join([name for name, _ in stack] + [region.name])
        stack.append((region.name, region))
        if not _OVERLOAD_DECORATOR_RE.match(raw, region.start_byte):
            definitions.setdefault(qualified, []).append(region)
    return definitions


def resolve_python_symbol(
    relative_path: str, raw: bytes, symbol: str
) -> tuple[str, tuple[int, ...]]:
    """Resolve ``symbol`` in one current Python file to ``(qualified, lines)``.

    Exact qualified names win; a bare name must match exactly one definition;
    ``Class.method`` may resolve through base classes defined in the same file
    when every base on the path is one.  Nothing is executed or imported.
    Raises ``ValueError`` with a stable reason otherwise.
    """

    name = str(symbol or "").strip()
    if not name or len(name) > 200:
        raise ValueError("symbol_invalid")
    if not str(relative_path).endswith(".py"):
        raise ValueError("structural_selection_unsupported")
    definitions = python_symbol_definitions(relative_path, raw)
    if not definitions:
        raise ValueError("structural_selection_unsupported")

    def lines_of(qualified: str) -> tuple[str, tuple[int, ...]]:
        return qualified, tuple(
            number
            for region in definitions[qualified]
            for number in range(region.start_line, region.end_line + 1)
        )

    if name in definitions:
        return lines_of(name)
    if "." not in name:
        matches = [
            qualified
            for qualified in definitions
            if qualified.rsplit(".", 1)[-1] == name
        ]
        if len(matches) == 1:
            return lines_of(matches[0])
        raise ValueError("symbol_ambiguous" if matches else "symbol_unknown")
    owner, _, member = name.rpartition(".")
    if owner not in definitions:
        raise ValueError("symbol_unknown")
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError, RecursionError):
        raise ValueError("structural_selection_unsupported")
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    if owner not in classes:
        raise ValueError("symbol_unknown")
    seen: set[str] = set()

    def walk(class_name: str) -> tuple[str, tuple[int, ...]] | None:
        if class_name in seen or len(seen) > 16:
            raise ValueError("symbol_inheritance_unresolved")
        seen.add(class_name)
        for base in classes[class_name].bases:
            base_name = base.id if isinstance(base, ast.Name) else None
            if base_name in {"object", "Generic", "Protocol", "ABC"}:
                continue
            if base_name is None or base_name not in classes:
                raise ValueError("symbol_inheritance_unresolved")
            candidate = f"{base_name}.{member}"
            if candidate in definitions:
                return lines_of(candidate)
            found = walk(base_name)
            if found is not None:
                return found
        return None

    found = walk(owner)
    if found is None:
        raise ValueError("symbol_unknown")
    return found


def build_structural_selection_outline(
    targets: Mapping[str, bytes], *, maximum_bytes: int = MAX_STRUCTURAL_OUTLINE_BYTES
) -> tuple[str, dict[str, Any]]:
    """Render bounded, factual Python definition identities and boundaries.

    The outline is shared by Discovery orientation and Plan-target selection.
    It contains no source body and grants no authority.  Class members are
    emitted as qualified selections with their own AST line ranges so an
    oversized class is not silently represented by its prefix.
    """

    lines: list[str] = []
    shown = omitted = 0
    budget = max(64, int(maximum_bytes)) - 64
    size = 0

    def add(entry: str, omitted_count: int = 1) -> bool:
        nonlocal size, omitted
        encoded = len(entry.encode("utf-8")) + 1
        if size + encoded > budget:
            omitted += omitted_count
            return False
        lines.append(entry)
        size += encoded
        return True

    for relative_path, raw in targets.items():
        definitions = python_symbol_definitions(relative_path, raw)
        header = f"path: {relative_path}"
        if not add(header, max(1, len(definitions))):
            continue
        top_level = [qualified for qualified in definitions if "." not in qualified]
        for qualified in top_level:
            regions = definitions[qualified]
            region = regions[0]
            children = [
                child
                for child in definitions
                if child.startswith(qualified + ".") and child.count(".") == 1
            ]
            entry = (
                f"- {qualified} ({region.kind}) lines "
                f"{region.start_line}-{regions[-1].end_line}"
            )
            if children:
                entry += ": " + ", ".join(
                    child.rsplit(".", 1)[-1] for child in children
                )
            if not add(entry, 1 + len(children)):
                continue
            shown += 1
            for child in children:
                child_region = definitions[child][0]
                if add(
                    f"  - {child} ({child_region.kind}) lines "
                    f"{child_region.start_line}-{definitions[child][-1].end_line}"
                ):
                    shown += 1
        omitted += sum(
            1
            for qualified in definitions
            if "." in qualified and qualified.count(".") > 1
        )
    if omitted:
        lines.append(f"outline truncated: {omitted} symbols not shown")
    outline = "\n".join(lines)
    return outline, {
        "outline_bytes": len(outline.encode("utf-8")),
        "symbols_shown": shown,
        "symbols_omitted": omitted,
    }


def _support_path(path: str) -> bool:
    return is_test_path(path) or not path.endswith(
        tuple(IMPLEMENTATION_SOURCE_EXTENSIONS)
    )


def _projected_record(
    root: Path,
    relative_path: str,
    text: str,
    table: tuple[bytes, ...],
    visible: set[int],
    *,
    identity: str,
    expected: bool,
    picks: tuple[SourceRegionPick, ...],
    omission_reason: str | None,
    target_hints: tuple[SourceTargetHint, ...] = (),
) -> MaterializedSourceFile:
    path = root / relative_path
    starts = [0]
    for line in table:
        starts.append(starts[-1] + len(line))
    runs = _line_runs(visible)
    regions = tuple(
        _SelectedRegion(
            start_byte=starts[first - 1],
            end_byte=starts[last],
            start_line=first,
            end_line=last,
            truncated_before=first > 1,
            truncated_after=last < len(table),
            content="",
        )
        for first, last in runs
    )
    content = _compose_span_content(text, regions) if regions else None
    # The existing target-hint ranking runs on the full file.  A match that a
    # visible region contains makes that region the record's primary target
    # span, exactly as a target-centred record would carry it.
    selection = (
        _select_hint_for_source(target_hints, relative_path, text)
        if target_hints and regions
        else None
    )
    hint = match_span = None
    match_count, eligibility, hint_status = 0, None, TARGET_HINT_ABSENT
    if selection is not None:
        hint, match_start, match_end, match_count = selection
        match_span = (match_start, match_end)
        hint_status = TARGET_HINT_MATCHED
        eligibility = _target_region_eligibility_reason(
            relative_path, text, match_start, match_end, hint.hint_type
        )
        if eligibility is None and hint.preservation_reference:
            eligibility = "preservation_reference"
    elif target_hints:
        hint_status = TARGET_HINT_NOT_FOUND
    primary = next(
        (
            index
            for index, region in enumerate(regions)
            if match_span is not None
            and region.start_byte <= match_span[0]
            and match_span[1] <= region.end_byte
        ),
        None,
    )
    spans = []
    for index, region in enumerate(regions):
        owners = [
            pick
            for pick in picks
            if any(region.start_line <= n <= region.end_line for n in pick.lines)
        ]
        spans.append(
            MaterializedSourceSpan(
                kind=SPAN_PRIMARY_TARGET if index == primary else SPAN_SELECTED_REGION,
                start_byte=region.start_byte,
                end_byte=region.end_byte,
                start_line=region.start_line,
                end_line=region.end_line,
                included_source_bytes=region.end_byte - region.start_byte,
                label=", ".join(dict.fromkeys(p.label for p in owners if p.label))
                or None,
                origin=owners[0].origin if owners else None,
            )
        )
    encoded_size = len(content.encode("utf-8")) if content is not None else 0
    anchor = primary if primary is not None else 0
    return MaterializedSourceFile(
        relative_path=relative_path,
        workspace_identity=identity,
        content=content,
        content_hash=(
            hashlib.sha256(content.encode("utf-8")).hexdigest()
            if content is not None
            else None
        ),
        version_identity=current_source_version_identity(path),
        status=SOURCE_STATUS_EXISTING if content is not None else SOURCE_STATUS_OMITTED,
        truncated=content is not None and len(visible) < len(table),
        source_length=path.stat().st_size,
        source_length_chars=len(text),
        included_prompt_length=len(content or ""),
        expected=expected,
        creation_authorized=False,
        omission_reason=None if content is not None else omission_reason,
        priority="P0" if expected else "P2",
        selection_strategy=(
            SELECTION_SELECTED_REGIONS
            if content is not None
            else SELECTION_OMITTED_TOTAL_BUDGET
        ),
        full_source_bytes=sum(len(line) for line in table),
        included_source_bytes=encoded_size,
        start_byte=regions[anchor].start_byte if regions else None,
        end_byte=regions[anchor].end_byte if regions else None,
        start_line=regions[anchor].start_line if regions else None,
        end_line=regions[anchor].end_line if regions else None,
        truncated_before=bool(regions and regions[0].truncated_before),
        truncated_after=bool(regions and regions[-1].truncated_after),
        target_hint=hint.text if hint else None,
        target_hint_type=hint.hint_type if hint else None,
        target_hint_authority=hint.authority if hint else None,
        target_hint_status=hint_status,
        target_match_count=match_count,
        target_match_start=match_span[0] if match_span else None,
        target_match_end=match_span[1] if match_span else None,
        target_region_eligibility_reason=eligibility,
        target_included=primary is not None,
        spans=tuple(spans),
    )


def _task_named_picks_first(
    root: Path,
    picks: tuple[SourceRegionPick, ...],
    task_text: str,
    source_cache: dict[str, str] | None,
    budget_bytes: int,
) -> tuple[tuple[SourceRegionPick, ...], int]:
    """Order the selected symbols the Task names first, and count them.

    ``PathSpec.match_file`` precedes ``Backend.match_file`` when the Task names
    both parts of the former; otherwise the symbol it mentions first leads.
    Only regions that fit completely are counted: a function shown in fragments
    cannot be edited, while a large class must not take the whole budget.
    """

    mentioned: dict[str, int] = {}
    for position, word in enumerate(re.findall(r"[A-Za-z_]\w*", task_text)):
        mentioned.setdefault(word, position)
    cache = source_cache if source_cache is not None else {}

    def rank(pick: SourceRegionPick) -> tuple[int, int]:
        parts = pick.label.removesuffix("()").split(".")
        found = [mentioned[part] for part in parts if part in mentioned]
        if pick.origin == REGION_ORIGIN_READ_FILE or not found:
            return (0, 0)
        return (-len(found), min(found))

    ordered = sorted(picks, key=rank)
    first: list[SourceRegionPick] = []
    for pick in ordered:
        path = (root / pick.path).resolve()
        if rank(pick) == (0, 0) or not path.is_relative_to(root) or not path.is_file():
            continue
        table = _source_line_table(_read_source_text(path, pick.path, cache) or "")
        lines = {number for number in pick.lines if 1 <= number <= len(table)}
        size = sum(len(table[number - 1]) for number in lines)
        size += _PREFIX_MARKER_BYTES + _SUFFIX_MARKER_BYTES
        if lines and size <= budget_bytes:
            budget_bytes -= size
            first.append(pick)
    return (*first, *(pick for pick in ordered if pick not in first)), len(first)


def project_source_regions(
    project_dir: Path,
    picks: Iterable[SourceRegionPick],
    *,
    workspace_identity: str,
    budget_bytes: int,
    maximum_regions: int = MAX_SELECTED_REGIONS,
    source_cache: dict[str, str] | None = None,
    expected_paths: Collection[str] = (),
    maximum_files: int | None = None,
    existing_paths: Collection[str] = (),
    priority_picks: int = 0,
    target_hints: Iterable[SourceTargetHint] = (),
) -> tuple[tuple[MaterializedSourceFile, ...], tuple[dict[str, Any], ...]]:
    """Allocate model-selected regions from one visible budget.

    Returns one record per selected path (in first-selection order) and one
    truthful report entry per pick.  ``existing_paths`` already have a record
    and are never projected twice.  The first ``priority_picks`` picks (Plan
    targets, symbols the Task names) are allocated in full before the others share what remains.
    """

    root = Path(project_dir).resolve()
    cache = source_cache if source_cache is not None else {}
    budget = max(0, int(budget_bytes))
    picks = tuple(picks)
    hints = tuple(target_hints or ())
    report: list[dict[str, Any]] = []
    texts: dict[str, str] = {}
    tables: dict[str, tuple[bytes, ...]] = {}
    usable: list[SourceRegionPick] = []

    order = {id(pick): index for index, pick in enumerate(picks)}

    def entry(pick: SourceRegionPick, status: str, reason: str | None, **extra):
        lines = tuple(pick.lines)
        report.append(
            {
                "_order": order.get(id(pick), len(order)),
                "path": pick.path,
                "label": pick.label,
                "origin": pick.origin,
                "region_lines": [min(lines), max(lines)] if lines else None,
                "status": status,
                "reason": reason,
                **extra,
            }
        )

    for pick in picks:
        relative_path = _safe_relative_path(pick.path)
        reason = None
        if not relative_path:
            reason = "unsafe_path"
        elif relative_path in existing_paths:
            reason = "path_already_materialized"
        else:
            path = (root / relative_path).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                reason = "unsafe_path"
            else:
                if not path.is_file():
                    reason = "expected_path_missing"
                elif _binary_or_unreadable(path):
                    reason = "unreadable_or_binary_file"
                elif relative_path not in texts:
                    text = _read_source_text(path, relative_path, cache)
                    if text is None:
                        reason = "source_reader_omitted"
                    else:
                        texts[relative_path] = text
                        tables[relative_path] = _source_line_table(text)
        if reason is None:
            table = tables[relative_path]
            lines = tuple(
                number
                for number in dict.fromkeys(pick.lines)
                if isinstance(number, int) and 1 <= number <= len(table)
            )
            if not lines:
                reason = "empty_region"
            else:
                normalized = replace(pick, path=relative_path, lines=lines)
                order[id(normalized)] = order[id(pick)]
                usable.append(normalized)
                continue
        entry(pick, "omitted", reason, region_bytes=0, shown_bytes=0)

    file_order = list(dict.fromkeys(pick.path for pick in usable))
    if maximum_files is not None:
        admitted_files = set(file_order[: max(0, maximum_files)])
    else:
        admitted_files = set(file_order)
    admitted = [pick for pick in usable if pick.path in admitted_files]
    active = admitted[: max(0, maximum_regions)]
    active_ids = {id(pick) for pick in active}
    extra = [pick for pick in usable if id(pick) not in active_ids]
    shown: dict[str, set[int]] = {pick.path: set() for pick in active}
    used = [0] * len(active)
    position = [0] * len(active)

    def grow(index: int, limit: int) -> str | None:
        pick = active[index]
        table = tables[pick.path]
        while position[index] < len(pick.lines):
            number = pick.lines[position[index]]
            size = len(table[number - 1])
            if used[index] + size > budget:
                return "maximum_total_source_bytes"
            if number not in shown[pick.path]:
                shown[pick.path].add(number)
                if _projection_cost(shown, tables) > limit:
                    shown[pick.path].discard(number)
                    return "maximum_total_source_bytes"
            used[index] += size
            position[index] += 1
        return None

    def add_if_it_fits(path: str, lines: Iterable[int]) -> bool:
        trial = {**shown, path: shown[path] | set(lines)}
        if _projection_cost(trial, tables) > budget:
            return False
        shown[path] = trial[path]
        return True

    first = min(max(0, priority_picks), len(active))
    for index in range(first):
        grow(index, budget)
    whole = {
        index
        for index in range(first, len(active))
        if add_if_it_fits(active[index].path, active[index].lines)
    }
    for path in shown:
        if any(pick.path == path and not pick.outline for pick in active):
            add_if_it_fits(path, range(1, len(tables[path]) + 1)) or shown[
                path
            ] and add_if_it_fits(path, _import_lines(path, b"".join(tables[path])))
    reasons: list[str | None] = []
    for index, pick in enumerate(active):
        if index >= first and index not in whole:
            left = budget - _projection_cost(shown, tables)
            if left >= _MIN_FRAGMENT_BYTES or not shown[pick.path]:
                grow(index, budget)
        reasons.append("maximum_total_source_bytes")
    if _projection_cost(shown, tables) > budget:  # pragma: no cover - invariant
        raise ValueError("source_projection_exceeded_visible_budget")

    for index, pick in enumerate(active):
        table = tables[pick.path]
        region_bytes = sum(len(table[n - 1]) for n in pick.lines)
        shown_bytes = sum(
            len(table[n - 1]) for n in pick.lines if n in shown[pick.path]
        )
        status = (
            "complete"
            if shown_bytes == region_bytes
            else "truncated" if shown_bytes else "omitted"
        )
        entry(
            pick,
            status,
            None if status == "complete" else reasons[index],
            region_bytes=region_bytes,
            shown_bytes=shown_bytes,
        )
    for pick in extra:
        table = tables[pick.path]
        entry(
            pick,
            "omitted",
            "maximum_files" if pick.path not in admitted_files else "maximum_regions",
            region_bytes=sum(len(table[n - 1]) for n in pick.lines),
            shown_bytes=0,
        )

    records: list[MaterializedSourceFile] = []
    for relative_path in file_order:
        if relative_path not in admitted_files:
            continue
        path_picks = tuple(pick for pick in active if pick.path == relative_path)
        if not path_picks:
            path_picks = tuple(pick for pick in usable if pick.path == relative_path)
        records.append(
            _projected_record(
                root,
                relative_path,
                texts[relative_path],
                tables[relative_path],
                shown.get(relative_path, set()),
                identity=workspace_identity,
                expected=relative_path in expected_paths,
                picks=path_picks,
                omission_reason=(
                    "maximum_regions"
                    if relative_path not in shown
                    else "maximum_total_source_bytes"
                ),
                target_hints=hints,
            )
        )
    report.sort(key=lambda item: item["_order"])
    for item in report:
        del item["_order"]
    return tuple(records), tuple(report)


def _prioritized_source_paths(
    root: Path,
    candidates: list[str],
    *,
    expected_set: set[str],
    supporting_set: set[str],
    target_hints: tuple[SourceTargetHint, ...],
    source_cache: dict[str, str],
    maximum_files: int,
) -> dict[str, str]:
    """Order candidate paths by deterministic source priority (P0 first).

    P0 expected editable files, P1 expected read-only/test files, P2 non-expected
    files containing a task target hint, P3 context-selected support files, and
    P4 anything else.  Ties keep the original candidate order.
    """

    ranked: list[tuple[tuple[int, int], str, str]] = []
    prescans = 0
    for index, relative_path in enumerate(candidates):
        if relative_path in expected_set:
            priority = "P1" if is_test_path(relative_path) else "P0"
        else:
            priority = "P3" if relative_path in supporting_set else "P4"
            if target_hints and prescans < maximum_files:
                path = (root / relative_path).resolve()
                try:
                    path.relative_to(root)
                except ValueError:
                    path = None
                if (
                    path is not None
                    and path.is_file()
                    and not _binary_or_unreadable(path)
                ):
                    prescans += 1
                    text = _read_source_text(path, relative_path, source_cache)
                    if text is not None and _select_hint_for_source(
                        target_hints, relative_path, text
                    ):
                        priority = "P2"
        ranked.append(((_PRIORITY_RANK[priority], index), relative_path, priority))
    ranked.sort(key=lambda item: item[0])
    return {relative_path: priority for _, relative_path, priority in ranked}


def _findings_placed_in_document(task_description: str, relative_path: str) -> bool:
    """Whether the Task directs its written findings into this document."""

    if not relative_path.endswith(_DOCUMENT_SUFFIXES):
        return False
    for sentence in _SENTENCE_BOUNDARY.split(str(task_description or "")):
        directive = _NEGATED_CHANGE_CLAUSE.sub(" ", sentence)
        for placed in _PLACED_FINDINGS.finditer(directive):
            if placed.group("path") == relative_path and not re.search(
                r"\bexamples?\b", directive[: placed.start()], re.IGNORECASE
            ):
                return True
    return False


def _creation_authorized_for_path(task_description: str, relative_path: str) -> bool:
    if _findings_placed_in_document(task_description, relative_path):
        return True
    text = str(task_description or "")
    lowered = text.lower()
    path_lower = relative_path.lower()
    start = 0
    while True:
        index = lowered.find(path_lower, start)
        if index < 0:
            return False
        window = text[max(0, index - 180) : index + len(relative_path) + 180]
        if _CREATION_WORD_RE.search(window):
            return True
        start = index + len(relative_path)


def planner_expected_source_paths(
    *,
    task_description: str,
    planner_contract: Mapping[str, Any] | None = None,
    additional_paths: Iterable[Any] = (),
) -> tuple[str, ...]:
    """Select explicit task/contract paths without walking the repository."""

    acceptance_paths = set(_independent_acceptance_file_paths(task_description))
    task_paths = extract_required_file_paths(task_description)
    return tuple(
        _ordered_unique_paths(
            [
                *(
                    path
                    for path in task_paths
                    if path not in acceptance_paths
                    or _explicitly_requested_for_modification(task_description, path)
                ),
                *planner_contract_source_paths(planner_contract),
                *planner_contract_test_paths(planner_contract),
                *additional_paths,
            ]
        )
    )


def plan_target_paths(plan: Any) -> tuple[str, ...]:
    """Extract only declared plan file targets for validation/repair fallback."""

    value = plan
    if isinstance(plan, str):
        try:
            value = json.loads(plan)
        except (TypeError, ValueError):
            return ()
    if not isinstance(value, list):
        return ()
    paths: list[str] = []
    for step in value:
        if not isinstance(step, Mapping):
            continue
        paths.extend(step.get("expected_files") or [])
        for operation in step.get("ops") or []:
            if isinstance(operation, Mapping):
                paths.append(operation.get("path"))
    return tuple(_ordered_unique_paths(paths))


def materialize_planner_source_context(
    project_dir: Path,
    *,
    task_description: str = "",
    planner_contract: Mapping[str, Any] | None = None,
    expected_paths: Iterable[Any] = (),
    supporting_paths: Iterable[Any] | None = None,
    workspace_identity: Any = None,
    maximum_files: int = MAX_RELEVANT_FILES,
    maximum_bytes_per_file: int | None = None,
    maximum_total_source_bytes: int | None = None,
    creation_authorized_paths: Iterable[Any] | None = None,
    source_cache: dict[str, str] | None = None,
    observation_hint_text: str = "",
    additional_target_hints: Iterable[SourceTargetHint] = (),
    region_picks: Iterable["SourceRegionPick"] = (),
) -> PlannerSourceMaterialization:
    """Materialize only named paths through the existing bounded source reader.

    ``region_picks`` are model-selected regions (P47-CORE-14).  They are
    allocated by ``project_source_regions`` from the same visible budget, so a
    selected region keeps its own lines instead of a first-match window.

    ``observation_hint_text`` may locate target regions but never contributes
    expected paths, creation authority, or task-authority hints.
    ``additional_target_hints`` may locate a post-Plan mutation span but never
    grants source or mutation authority; callers must re-ground and verify it.
    """

    if maximum_total_source_bytes is None:
        maximum_total_source_bytes = visible_source_budget(task_description)
    if maximum_bytes_per_file is None:
        maximum_bytes_per_file = MAX_IMPLEMENTATION_SOURCE_CHARS
    root = Path(project_dir).resolve()
    identity = _workspace_identity_text(root, workspace_identity)
    region_picks = tuple(region_picks or ())
    declared_expected_paths = [
        *planner_contract_source_paths(planner_contract),
        *planner_contract_test_paths(planner_contract),
        *expected_paths,
    ]
    declared_expected_set = set(_ordered_unique_paths(declared_expected_paths))
    requested_expected_paths = [
        *planner_expected_source_paths(
            task_description=task_description,
            planner_contract=planner_contract,
        ),
        *declared_expected_paths,
    ]
    unsafe_expected = _unsafe_requested_paths(requested_expected_paths)
    expected = _ordered_unique_paths(requested_expected_paths)
    expected_set = set(expected)
    task_text = str(task_description or "")
    creation_authorized_set = set(
        _ordered_unique_paths(creation_authorized_paths or ())
    )
    selected_supporting = list(supporting_paths or ())
    if supporting_paths is None:
        try:
            from app.services.project.source_imports import (
                python_test_source_context_from_tests,
            )

            selected_supporting = extract_required_file_paths(
                python_test_source_context_from_tests(root)
            )
        except Exception:
            selected_supporting = []
    selected_supporting = list(
        _ordered_unique_paths(
            [
                *_acceptance_context_supporting_paths(root, task_text),
                *selected_supporting,
            ]
        )
    )
    supporting_set = set(_ordered_unique_paths(selected_supporting))
    candidates = _ordered_unique_paths([*expected, *selected_supporting])
    target_hints = extract_source_target_hints(
        task_text,
        planner_contract=planner_contract,
        observation_text=observation_hint_text,
        additional_hints=additional_target_hints,
    )
    source_cache = source_cache if source_cache is not None else {}
    priorities = _prioritized_source_paths(
        root,
        candidates,
        expected_set=expected_set,
        supporting_set=supporting_set,
        target_hints=target_hints,
        source_cache=source_cache,
        maximum_files=maximum_files,
    )
    named_tests = [
        path
        for path in priorities
        if path in expected_set and is_test_path(path) and (root / path).is_file()
    ]
    test_support = {
        path: names
        for path, names in _test_support_names(root, named_tests, source_cache).items()
        if path not in expected_set
    }
    for path in test_support:
        priorities[path] = "P3"
    selected = [path for path in priorities if path not in test_support]
    # Helpers come just before the tests that use them.
    first_test = next((i for i, p in enumerate(selected) if p in named_tests), 0)
    selected[first_test:first_test] = test_support
    kept_for_tests = (
        min(
            MAX_SOURCE_CONTENT_PER_FILE_CHARS * len(named_tests),
            maximum_total_source_bytes // 3,
        )
        if named_tests
        else 0
    )
    records: list[MaterializedSourceFile] = [
        MaterializedSourceFile(
            relative_path=relative_path,
            workspace_identity=identity,
            content=None,
            content_hash=None,
            version_identity=None,
            status=SOURCE_STATUS_UNREADABLE,
            truncated=False,
            source_length=None,
            source_length_chars=None,
            included_prompt_length=0,
            expected=True,
            creation_authorized=False,
            omission_reason="unsafe_path",
            priority="P0",
        )
        for relative_path in unsafe_expected
    ]
    unavailable: list[str] = [
        f"{relative_path}:unsafe_path" for relative_path in unsafe_expected
    ]
    unresolved_mentions: list[str] = []
    region_report: list[dict[str, Any]] = []
    named_context: list[str] = []
    total_bytes = 0

    def _file_share(relative_path: str) -> int:
        """Edited implementation shares the budget; other files are capped."""

        def is_implementation(path: str) -> bool:
            return path in expected_set and not _support_path(path)

        recorded = {item.relative_path for item in records}
        remaining = maximum_total_source_bytes - total_bytes
        if is_implementation(relative_path):
            waiting = [path for path in selected if is_implementation(path)]
            floor = MAX_SOURCE_CONTENT_PER_FILE_CHARS
            ceiling = maximum_total_source_bytes
            if not region_picks:
                remaining = max(0, remaining - kept_for_tests)
        else:
            waiting = named_context
            if not region_picks and named_tests:
                waiting = [path for path in selected if not is_implementation(path)]
                waiting = [p for p in waiting if p in expected_set or p in test_support]
            floor = 0 if relative_path in waiting else remaining
            if relative_path in test_support:
                # Shown once, used by every named test.
                floor = min(remaining, MAX_SOURCE_CONTENT_PER_FILE_CHARS // 2)
            ceiling = MAX_SOURCE_CONTENT_PER_FILE_CHARS
        share = remaining // max(1, sum(path not in recorded for path in waiting))
        return min(ceiling, max(floor, share))

    def _materialize_one(index: int, relative_path: str) -> None:
        nonlocal total_bytes
        is_expected = relative_path in expected_set
        priority = priorities[relative_path]
        creation_authorized = is_expected and (
            relative_path in creation_authorized_set
            or _creation_authorized_for_path(task_text, relative_path)
        )
        if index >= maximum_files:
            status = SOURCE_STATUS_OMITTED
            reason = "maximum_files"
            records.append(
                MaterializedSourceFile(
                    relative_path=relative_path,
                    workspace_identity=identity,
                    content=None,
                    content_hash=None,
                    version_identity=None,
                    status=status,
                    truncated=False,
                    source_length=None,
                    source_length_chars=None,
                    included_prompt_length=0,
                    expected=is_expected,
                    creation_authorized=creation_authorized,
                    omission_reason=reason,
                    priority=priority,
                    selection_strategy=SELECTION_OMITTED_TOTAL_BUDGET,
                )
            )
            if is_expected:
                unavailable.append(f"{relative_path}:{reason}")
            return

        path = (root / relative_path).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            status = SOURCE_STATUS_UNREADABLE
            reason = "unsafe_path"
            path = root / "__unsafe__"
        else:
            reason = None

        if reason == "unsafe_path":
            records.append(
                MaterializedSourceFile(
                    relative_path=relative_path,
                    workspace_identity=identity,
                    content=None,
                    content_hash=None,
                    version_identity=None,
                    status=SOURCE_STATUS_UNREADABLE,
                    truncated=False,
                    source_length=None,
                    source_length_chars=None,
                    included_prompt_length=0,
                    expected=is_expected,
                    creation_authorized=False,
                    omission_reason=reason,
                    priority=priority,
                )
            )
            if is_expected:
                unavailable.append(f"{relative_path}:{reason}")
            return

        if not path.is_file():
            status = SOURCE_STATUS_NEW if creation_authorized else SOURCE_STATUS_MISSING
            reason = None if creation_authorized else "expected_path_missing"
            records.append(
                MaterializedSourceFile(
                    relative_path=relative_path,
                    workspace_identity=identity,
                    content=None,
                    content_hash=None,
                    version_identity=None,
                    status=status,
                    truncated=False,
                    source_length=None,
                    source_length_chars=None,
                    included_prompt_length=0,
                    expected=is_expected,
                    creation_authorized=creation_authorized,
                    omission_reason=reason,
                    priority=priority,
                    selection_strategy=(
                        SELECTION_NEW_FILE if creation_authorized else None
                    ),
                )
            )
            if is_expected and reason:
                required = (
                    relative_path in declared_expected_set
                    or _requires_existing_source(task_text, relative_path)
                )
                (unavailable if required else unresolved_mentions).append(
                    f"{relative_path}:{reason}"
                )
            return

        binary_reason = _binary_or_unreadable(path)
        if binary_reason:
            records.append(
                MaterializedSourceFile(
                    relative_path=relative_path,
                    workspace_identity=identity,
                    content=None,
                    content_hash=None,
                    version_identity=current_source_version_identity(path),
                    status=SOURCE_STATUS_UNREADABLE,
                    truncated=False,
                    source_length=path.stat().st_size,
                    source_length_chars=None,
                    included_prompt_length=0,
                    expected=is_expected,
                    creation_authorized=False,
                    omission_reason=binary_reason,
                    priority=priority,
                )
            )
            if is_expected:
                unavailable.append(f"{relative_path}:{binary_reason}")
            return

        text = _read_source_text(path, relative_path, source_cache)
        full_bytes = len(text.encode("utf-8")) if text is not None else None
        region: _SelectedRegion | None = None
        regions: tuple[_SelectedRegion, ...] = ()
        selected_hint: SourceTargetHint | None = None
        match_span: tuple[int, int] | None = None
        match_count = 0
        target_region_eligibility_reason: str | None = None
        strategy: str | None = None
        hint_status = TARGET_HINT_ABSENT

        if total_bytes >= maximum_total_source_bytes:
            content = None
            status = SOURCE_STATUS_OMITTED
            omission_reason = "maximum_total_source_bytes"
            strategy = SELECTION_OMITTED_TOTAL_BUDGET
        elif text is None:
            content = None
            status = SOURCE_STATUS_OMITTED
            omission_reason = "source_reader_omitted"
        else:
            selection = _select_hint_for_source(target_hints, relative_path, text)
            if selection is not None:
                selected_hint, match_start, match_end, match_count = selection
                match_span = (match_start, match_end)
                hint_status = TARGET_HINT_MATCHED
                target_region_eligibility_reason = _target_region_eligibility_reason(
                    relative_path,
                    text,
                    match_start,
                    match_end,
                    selected_hint.hint_type,
                )
                if (
                    target_region_eligibility_reason is None
                    and selected_hint.preservation_reference
                ):
                    target_region_eligibility_reason = "preservation_reference"
            elif target_hints:
                hint_status = TARGET_HINT_NOT_FOUND
            remaining = maximum_total_source_bytes - total_bytes
            if remaining < _MIN_FRAGMENT_BYTES and not is_expected:
                remaining = remaining if full_bytes <= remaining else 0
            cap = min(maximum_bytes_per_file, remaining, _file_share(relative_path))
            region = _select_source_region(
                text, budget_bytes=cap, match_span=match_span
            )
            if (
                region is None
                and selected_hint is not None
                and selected_hint.hint_type == HINT_TYPE_SYMBOL
            ):
                # The whole definition does not fit: show it from its first line.
                match_span = (
                    match_span[0],
                    match_span[0] + len(selected_hint.text.encode("utf-8")),
                )
                region = _select_source_region(
                    text, budget_bytes=cap, match_span=match_span
                )
            if region is None and match_span is not None:
                # The target could not be fitted; fall back to the bounded head
                # without claiming target grounding.
                match_span = None
                selected_hint = None
                match_count = 0
                hint_status = TARGET_HINT_NOT_FOUND
                region = _select_source_region(text, budget_bytes=cap, match_span=None)
            outline = (
                _outline_pick(
                    root,
                    relative_path,
                    text.encode("utf-8"),
                    task_text=task_text,
                    users=[item.content for item in records if item.content],
                )
                if (
                    match_span is None
                    or match_count > 1
                    # A searched name is often only imported here.
                    or selected_hint.authority == HINT_AUTHORITY_DISCOVERY_OBSERVATION
                )
                and not is_expected
                and not is_test_path(relative_path)
                and full_bytes > cap
                else None
            )
            if (
                (relative_path in named_tests and full_bytes > cap)
                or relative_path in test_support
            ) and (match_span is None or match_count > 1):
                outline = _test_outline_pick(
                    relative_path,
                    text.encode("utf-8"),
                    task_text=task_text,
                    names=test_support.get(relative_path),
                    room=cap,
                )
            if outline is not None:
                projected, report = project_source_regions(
                    root,
                    (outline,),
                    workspace_identity=identity,
                    budget_bytes=cap,
                    source_cache=source_cache,
                    expected_paths=expected_set,
                    target_hints=target_hints,
                )
                if projected and projected[0].content is not None:
                    records.append(replace(projected[0], priority=priority))
                    region_report.extend(report)
                    total_bytes += projected[0].included_source_bytes
                    return
            if region is None:
                content = None
                status = SOURCE_STATUS_OMITTED
                omission_reason = "maximum_total_source_bytes"
                strategy = SELECTION_OMITTED_TOTAL_BUDGET
            else:
                head_pair = (
                    _select_structural_head_regions(
                        text,
                        budget_bytes=cap,
                        primary=region,
                        match_span=match_span,
                    )
                    if match_span is not None
                    and _structural_head_span_requested(
                        task_text, relative_path, is_expected=is_expected
                    )
                    else None
                )
                if head_pair is not None:
                    region = head_pair[1]
                    regions = head_pair
                    content = _compose_span_content(text, regions)
                else:
                    regions = (region,)
                    content = region.content
                status = SOURCE_STATUS_EXISTING
                omission_reason = None
                if head_pair is not None:
                    strategy = SELECTION_TARGET_WITH_STRUCTURAL_HEAD
                elif not region.truncated_before and not region.truncated_after:
                    strategy = SELECTION_FULL_FILE
                elif match_span is None:
                    strategy = SELECTION_HEAD_FALLBACK
                elif (
                    selected_hint is not None
                    and selected_hint.hint_type in _EXACT_HINT_TYPES
                ):
                    strategy = SELECTION_TARGET_EXACT
                else:
                    strategy = SELECTION_TARGET_SYMBOL

        target_included = bool(
            region is not None
            and match_span is not None
            and region.start_byte <= match_span[0]
            and match_span[1] <= region.end_byte
        )

        if content is None:
            included_length = 0
            content_hash = None
            truncated = False
        else:
            included_length = len(content)
            total_bytes += len(content.encode("utf-8"))
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            truncated = bool(
                region is not None
                and (region.truncated_before or region.truncated_after)
            )

        if status == SOURCE_STATUS_OMITTED and is_expected:
            unavailable.append(f"{relative_path}:{omission_reason or 'source_omitted'}")
        records.append(
            MaterializedSourceFile(
                relative_path=relative_path,
                workspace_identity=identity,
                content=content,
                content_hash=content_hash,
                version_identity=current_source_version_identity(path),
                status=status,
                truncated=truncated,
                source_length=path.stat().st_size,
                source_length_chars=len(text) if text is not None else None,
                included_prompt_length=included_length,
                expected=is_expected,
                creation_authorized=False,
                omission_reason=omission_reason,
                priority=priority,
                selection_strategy=strategy,
                full_source_bytes=full_bytes,
                included_source_bytes=(
                    len(content.encode("utf-8")) if content is not None else 0
                ),
                start_byte=region.start_byte if region else None,
                end_byte=region.end_byte if region else None,
                start_line=region.start_line if region else None,
                end_line=region.end_line if region else None,
                truncated_before=bool(region and region.truncated_before),
                truncated_after=bool(region and region.truncated_after),
                target_hint=selected_hint.text if selected_hint else None,
                target_hint_type=selected_hint.hint_type if selected_hint else None,
                target_hint_authority=(
                    selected_hint.authority if selected_hint else None
                ),
                target_hint_status=hint_status,
                target_match_count=match_count,
                target_match_start=match_span[0] if match_span else None,
                target_match_end=match_span[1] if match_span else None,
                target_region_eligibility_reason=target_region_eligibility_reason,
                target_included=target_included,
                spans=_source_spans(regions) if regions else (),
            )
        )

    if not region_picks:
        for index, relative_path in enumerate(selected):
            _materialize_one(index, relative_path)
    else:
        # P47-CORE-14 staged allocation, one visible budget: Task-declared
        # implementation first, then model-selected regions (search-hit symbols
        # and read_file bodies) through the shared projection, then the tests
        # and documents the Task names from the share kept for them, then the
        # remaining deterministic support (imports, other observed paths), then
        # selections that fell only on tests or documentation.
        picks = _with_authoritative_hint_picks(
            root,
            tuple(pick for pick in region_picks if _safe_relative_path(pick.path)),
            target_hints,
            source_cache,
        )
        exports = _package_export_picks(
            root,
            [
                *(path for path in expected if not _support_path(path)),
                *(pick.path for pick in picks if not pick.support),
            ],
            source_cache,
        )
        taken = {*expected_set, *(pick.path for pick in picks)}
        exports = tuple(pick for pick in exports if pick.path not in taken)
        picks = (*picks, *exports)
        pick_paths = set(_ordered_unique_paths(pick.path for pick in picks))
        unpicked = [path for path in selected if path not in pick_paths]
        named_context = [
            path
            for path in unpicked
            if path in expected_set and _support_path(path) and (root / path).is_file()
        ]
        # ``tests/test_cli.py`` names the module it is about, so that module
        # shares what is kept for the files the Task names.
        tested = {
            Path(path).stem.removeprefix("test_").removesuffix("_test")
            for path in expected_set
            if is_test_path(path)
        }
        others = [path for path in unpicked if path not in expected_set]
        named_context[:0] = [path for path in others if Path(path).stem in tested]
        named_context[:0] = [path for path in others if path in test_support]
        named_context = _ordered_unique_paths(named_context)
        others = [path for path in others if path not in named_context]
        kept_for_context = min(
            MAX_SOURCE_CONTENT_PER_FILE_CHARS * len(named_context),
            maximum_total_source_bytes // 3,
        )
        stages: list[tuple[str, Any]] = [
            (
                "paths",
                [
                    path
                    for path in unpicked
                    if path in expected_set and path not in named_context
                ],
            ),
            ("picks", tuple(pick for pick in picks if not pick.support)),
            ("paths", named_context),
            ("paths", others),
            ("picks", tuple(pick for pick in picks if pick.support)),
        ]
        position = 0
        for kind, items in stages:
            if kind == "paths":
                for relative_path in items:
                    _materialize_one(position, relative_path)
                    position += 1
                continue
            if not items:
                continue
            waiting = not any(item.relative_path in named_context for item in records)
            remaining_bytes = max(
                0,
                maximum_total_source_bytes
                - total_bytes
                - (kept_for_context if waiting else 0),
            )
            leading = tuple(pick for pick in items if pick in exports)
            items, named_first = _task_named_picks_first(
                root,
                tuple(pick for pick in items if pick not in exports),
                task_text,
                source_cache,
                remaining_bytes,
            )
            items = (*leading, *items)
            named_first += len(leading)
            projected, report = project_source_regions(
                root,
                items,
                workspace_identity=identity,
                budget_bytes=remaining_bytes,
                priority_picks=named_first,
                source_cache=source_cache,
                expected_paths=expected_set,
                maximum_files=max(0, maximum_files - position),
                existing_paths={item.relative_path for item in records},
                target_hints=target_hints,
            )
            for record in projected:
                records.append(record)
                total_bytes += record.included_source_bytes
                position += 1
                if record.status == SOURCE_STATUS_OMITTED and record.expected:
                    unavailable.append(
                        f"{record.relative_path}:{record.omission_reason or 'source_omitted'}"
                    )
            region_report.extend(report)

    # A mention that resolves to no file is tolerated only beside source that
    # does ground the Task.  Its record stays ``missing``: no write authority.
    if not any(
        item.content is not None or item.creation_authorized for item in records
    ):
        unavailable.extend(unresolved_mentions)

    return PlannerSourceMaterialization(
        workspace_identity=identity,
        files=tuple(records),
        maximum_files=maximum_files,
        maximum_bytes_per_file=maximum_bytes_per_file,
        maximum_total_source_bytes=maximum_total_source_bytes,
        materialized_source_bytes=sum(
            len(item.content.encode("utf-8"))
            for item in records
            if item.content is not None
        ),
        unavailable_reasons=tuple(dict.fromkeys(unavailable)),
        region_report=tuple(region_report),
    )


def materialized_source_file(
    materialization: Any, relative_path: str
) -> MaterializedSourceFile | None:
    normalized = _safe_relative_path(relative_path)
    if not normalized:
        return None
    if isinstance(materialization, PlannerSourceMaterialization):
        return materialization.file_map().get(normalized)
    files = getattr(materialization, "files", None)
    if isinstance(files, Mapping):
        value = files.get(normalized)
        return value if isinstance(value, MaterializedSourceFile) else None
    return None


def materialized_source_content(
    materialization: Any, relative_path: str, project_dir: Path
) -> str | None:
    record = materialized_source_file(materialization, relative_path)
    if record is None or record.status != SOURCE_STATUS_EXISTING:
        return None
    root = Path(project_dir).resolve()
    if record.workspace_identity != str(root):
        return None
    path = (root / record.relative_path).resolve()
    if current_source_version_identity(path) != record.version_identity:
        return None
    return record.content


def _selected_region_lines(item: MaterializedSourceFile) -> list[str]:
    """Name each selected region and its exact visible lines (P47-CORE-14)."""

    if item.selection_strategy != SELECTION_SELECTED_REGIONS:
        return []
    regions = list(item.spans)
    if not regions:
        return []
    if all(span.origin == REGION_ORIGIN_OUTLINE for span in regions):
        return ["visible_regions: selected definitions; other code is not shown."]
    return [
        "visible_regions: "
        + "; ".join(
            f"{span.label or 'region'} lines {span.start_line}-{span.end_line}"
            + (f" ({span.origin})" if span.origin else "")
            for span in regions
        ),
        "Elision markers between regions are not source text.",
    ]


def _selected_regions_bound_note(materialization: PlannerSourceMaterialization) -> str:
    if any(
        item.selection_strategy == SELECTION_SELECTED_REGIONS
        for item in materialization.files
    ):
        return " (selected regions share the total instead)"
    return ""


def _region_report_lines(materialization: PlannerSourceMaterialization) -> list[str]:
    """Truthfully list selected regions that were cut, omitted or displaced."""

    lines = []
    for entry in materialization.region_report:
        status = entry.get("status")
        if status == "complete":
            continue
        span = entry.get("region_lines") or []
        where = f" lines {span[0]}-{span[1]}" if len(span) == 2 else ""
        label = entry.get("label") or "region"
        lines.append(
            f"- {entry.get('path')}: {label}{where}: {status}"
            + (f" ({entry.get('reason')})" if entry.get("reason") else "")
        )
    if not lines:
        return []
    return ["selected_regions_not_fully_shown:", *lines[:16]]


def _visible_span_lines(item: MaterializedSourceFile) -> list[str]:
    """Identify every visible range when more than one span is supplied."""

    if item.selection_strategy == SELECTION_SELECTED_REGIONS:
        return _selected_region_lines(item)
    if len(item.spans) < 2:
        return []
    return [
        "visible_spans: "
        + "; ".join(
            f"{span.kind} lines {span.start_line}-{span.end_line}"
            for span in item.spans
        ),
        "Each visible span is a separate exact region of the same file version;"
        " the elision markers between them are not source text.",
    ]


def render_planner_source_materialization(
    materialization: PlannerSourceMaterialization | None,
    *,
    provider_safe: bool = False,
    additional_candidate_paths: Iterable[Any] = (),
) -> str:
    if provider_safe:
        return _render_provider_planner_source_materialization(
            materialization,
            additional_candidate_paths=additional_candidate_paths,
        )
    if materialization is None or not materialization.files:
        return ""
    lines = [
        "## CURRENT SOURCE MATERIALIZATION",
        "The following current workspace source was read before planning and is authoritative evidence.",
        "Exact edits may rely only on the supplied current source and its provenance.",
        "A future read_file command is not planning-time evidence.",
        "replace_in_file.old_text must occur in the materialized version for the exact path and version.",
        "New files may use write_file only when their status is new_file_authorized_for_creation.",
        "Omitted or truncated source does not authorize fabricated exact replacement.",
        "Each visible region was deliberately selected around the task target; use the visible text.",
        "Never reconstruct a whole file from a partial excerpt.",
        (
            "Bounds: "
            f"maximum files={materialization.maximum_files}, "
            f"maximum bytes per file={materialization.maximum_bytes_per_file}"
            + _selected_regions_bound_note(materialization)
            + ", "
            f"maximum total source bytes={materialization.maximum_total_source_bytes}."
        ),
        "workspace_identity: current isolated task workspace",
    ]
    for item in materialization.files:
        lines.extend(
            [
                f"### {item.relative_path}",
                f"status: {item.status}",
                f"expected: {str(item.expected).lower()}",
                f"creation_authorized: {str(item.creation_authorized).lower()}",
                f"version_identity: {item.version_identity or '(none)'}",
                f"content_hash: {item.content_hash or '(none)'}",
                f"selection_strategy: {item.selection_strategy or '(none)'}",
                (
                    "visible_lines: "
                    + (
                        f"{item.start_line}-{item.end_line}"
                        if item.start_line is not None
                        else "(none)"
                    )
                ),
                f"target_hint: {item.target_hint or '(none)'}",
                f"target_included: {str(item.target_included).lower()}",
                f"truncated: {str(item.truncated).lower()}",
                f"omission_reason: {item.omission_reason or '(none)'}",
            ]
        )
        lines.extend(_visible_span_lines(item))
        if item.content is not None:
            lines.extend(["content:", item.content])
        else:
            lines.append("content: (not supplied)")
    lines.extend(_region_report_lines(materialization))
    if materialization.unavailable_reasons:
        lines.append(
            "planning_source_materialization_unavailable: "
            + ", ".join(materialization.unavailable_reasons)
        )
    return "\n".join(lines)


def _legacy_replace_source_available(
    materialization: PlannerSourceMaterialization,
    additional_candidate_paths: Iterable[Any] = (),
) -> bool:
    """Whether Planning was given current source it may copy an exact ``old`` from.

    The scope is the semantic inventory's: an ``expected`` record, or a path
    the completed read-only observation selected.  A truncated record still
    qualifies: validation verifies ``old`` against the version-fenced full file
    (Phase 32H-1, GR5), so a missing, stale or non-unique ``old`` fails closed.
    Truncation never grants whole-file rewrite (GR2); see
    ``provider_complete_existing_source_available``.  New-file and
    omitted-source records still cannot invite fabricated ``old`` text.
    """

    from app.services.orchestration.validation.path_authority import (
        PathAuthorityError,
        declare,
    )

    observed: set[str] = set()
    for value in additional_candidate_paths or ():
        try:
            observed.add(declare(value).value)
        except (PathAuthorityError, TypeError, ValueError):
            continue
    return any(
        item.status == SOURCE_STATUS_EXISTING
        and (
            item.expected
            or item.relative_path in observed
            or item.selection_strategy == SELECTION_SELECTED_REGIONS
        )
        and item.content is not None
        and int(item.included_source_bytes or 0) > 0
        for item in materialization.files
    )


def provider_complete_existing_source_available(
    materialization: PlannerSourceMaterialization | None,
) -> bool:
    """Whether an expected existing file's complete source was materialized.

    Only this makes the whole-file ``write_file`` route of the existing-file
    mutation contract truthful (GR2 rejects partial-source rewrites).
    """

    if not isinstance(materialization, PlannerSourceMaterialization):
        return False
    return any(
        item.status == SOURCE_STATUS_EXISTING
        and item.expected
        and item.content is not None
        and not item.truncated
        and int(item.included_source_bytes or 0) > 0
        for item in materialization.files
    )


def provider_planning_contract_capabilities(
    materialization: PlannerSourceMaterialization | None,
    *,
    additional_candidate_paths: Iterable[Any] = (),
) -> tuple[bool, bool]:
    """Return ``(semantic_available, grounded_legacy_available)``.

    Semantic availability is derived from the same filtered inventory that
    renders provider-visible target handles.  Legacy replacement availability
    follows ``_legacy_replace_source_available``.
    """

    if not isinstance(materialization, PlannerSourceMaterialization):
        return False, False
    from app.services.orchestration.planning.semantic_target_inventory import (
        build_semantic_target_inventory,
    )

    inventory = build_semantic_target_inventory(
        materialization,
        additional_candidate_paths=additional_candidate_paths,
    )
    return bool(inventory.handles), _legacy_replace_source_available(
        materialization, additional_candidate_paths
    )


def _render_provider_planner_source_materialization(
    materialization: PlannerSourceMaterialization | None,
    *,
    additional_candidate_paths: Iterable[Any] = (),
) -> str:
    """Render only provider-safe source facts and opaque target handles."""

    if materialization is None or not materialization.files:
        return ""
    from app.services.orchestration.planning.semantic_target_inventory import (
        build_semantic_target_inventory,
    )

    inventory = build_semantic_target_inventory(
        materialization,
        additional_candidate_paths=additional_candidate_paths,
    )
    grounded_legacy = _legacy_replace_source_available(
        materialization, additional_candidate_paths
    )
    handles = {handle.path: handle for handle in inventory.handles}
    lines = [
        "## CURRENT SOURCE MATERIALIZATION",
        "The following bounded current workspace source is planning evidence.",
        "Use only the supplied visible source and the Orchestrator-issued target handles.",
        "A future read_file command is not planning-time evidence.",
        "Omitted or truncated source does not authorize fabricated exact replacement.",
        "Never reconstruct a whole file from a partial excerpt.",
        (
            "Bounds: "
            f"maximum files={materialization.maximum_files}, "
            f"maximum bytes per file={materialization.maximum_bytes_per_file}"
            + _selected_regions_bound_note(materialization)
            + ", "
            f"maximum total source bytes={materialization.maximum_total_source_bytes}."
        ),
    ]
    if inventory.handles:
        lines[4:4] = [
            "A listed target_id may be used for replace_in_file; its `new` replaces only "
            "target_region_text (JSON string), not the file or function; for changes "
            "outside it, use another grounded operation.",
            "Do not invent target IDs or emit selector internals, offsets, versions, or hashes.",
            "When no target_id is listed, legacy replace_in_file uses exact old/new source evidence.",
        ]
    elif grounded_legacy:
        lines[4:4] = [
            "Semantic target mode is unavailable for this task. Do not emit target_id.",
            "Legacy replace_in_file may use exact old/new from the supplied current source evidence.",
            "Copy old verbatim from text supplied for that path, including read-only observation text; "
            "it is verified against the current full file and a missing, stale or non-unique old is rejected.",
        ]
    else:
        lines[4:4] = [
            "Semantic target mode is unavailable for this task. Do not emit target_id.",
            "Legacy replace_in_file is unavailable because no exact current source evidence is supplied.",
            "Use only non-replace operations that do not require fabricated existing-file content.",
        ]
    displaced = {
        entry.get("path")
        for entry in materialization.region_report[:16]
        if entry.get("status") == "displaced"
    }
    not_shown = []
    for item in materialization.files:
        # The region report below already states an unexpected file's displacement.
        if item.content is None and not item.expected:
            if item.relative_path not in displaced:
                not_shown.append(item.relative_path)
            continue
        handle = handles.get(item.relative_path)
        record_lines = [
            f"### {item.relative_path}",
            f"status: {item.status}",
            f"expected: {str(item.expected).lower()}",
            f"creation_authorized: {str(item.creation_authorized).lower()}",
            f"truncated: {str(item.truncated).lower()}",
            f"omission_reason: {item.omission_reason or '(none)'}",
        ]
        if handle is not None:
            record_lines.extend(handle.provider_disclosure_lines())
        record_lines.extend(_selected_region_lines(item))
        lines.extend(record_lines)
        if item.content is not None:
            lines.extend(["content:", item.content])
        else:
            lines.append("content: (not supplied)")
    if not_shown:
        lines.append("Related files whose source is not shown: " + ", ".join(not_shown))
    lines.extend(_region_report_lines(materialization))
    if materialization.unavailable_reasons:
        lines.append(
            "planning_source_materialization_unavailable: "
            + ", ".join(materialization.unavailable_reasons)
        )
    return "\n".join(lines)


def _rendered_record_content(prompt: str, item: MaterializedSourceFile) -> str | None:
    """Return the source text rendered for ``item``'s section of ``prompt``.

    Every source renderer emits ``### <path>`` then ``status: <status>`` and,
    when content is supplied, a ``content:`` line before the next section.
    """

    if item.content is None or not prompt:
        return None
    header = f"### {item.relative_path}\nstatus: {item.status}\n"
    start = prompt.find(header)
    while start >= 0:
        cursor = start + len(header)
        bounds = [
            index
            for index in (prompt.find("\n### ", cursor), prompt.find("\n## ", cursor))
            if index >= 0
        ]
        marker = prompt.find("\ncontent:\n", cursor, min(bounds, default=len(prompt)))
        if marker >= 0:
            body = marker + len("\ncontent:\n")
            if prompt.startswith(item.content, body):
                return item.content
            ends = [
                index
                for index in (prompt.find("\n### ", body), prompt.find("\n## ", body))
                if index >= 0
            ]
            excerpt = prompt[body : min(ends, default=len(prompt))]
            if excerpt and not excerpt.startswith("(not supplied)"):
                return excerpt
        start = prompt.find(header, start + 1)
    return None


def describe_provider_visible_source(
    prompt: str,
    materialization: PlannerSourceMaterialization | None,
    *,
    origin: str,
    not_rendered_reason: str | None = None,
) -> list[dict[str, Any]]:
    """Describe, per record, whether its source reached the provider ``prompt``.

    Builder materialization and provider-visible evidence may differ: a record
    a prompt builder produced but did not render stays listed with
    ``provider_visible=False`` and the reason, so retained metadata can never
    imply the provider saw it.
    """

    if not isinstance(materialization, PlannerSourceMaterialization):
        return []
    records: list[dict[str, Any]] = []
    for item in materialization.files:
        rendered = _rendered_record_content(prompt, item)
        if rendered is not None:
            suppression_reason = None
        elif item.content is None:
            suppression_reason = (
                f"content_not_materialized:{item.omission_reason or item.status}"
            )
        else:
            suppression_reason = not_rendered_reason or "not_rendered_in_final_prompt"
        records.append(
            {
                "origin": origin,
                "relative_path": item.relative_path,
                "status": item.status,
                "expected": item.expected,
                "planning_visible": item.planning_visible,
                "version_identity": item.version_identity,
                "content_hash": item.content_hash,
                "start_byte": item.start_byte,
                "end_byte": item.end_byte,
                "start_line": item.start_line,
                "end_line": item.end_line,
                "spans": [[span.start_line, span.end_line] for span in item.spans],
                "included_source_bytes": item.included_source_bytes,
                "truncated": item.truncated,
                "provider_visible": rendered is not None,
                "provider_rendering": (
                    None
                    if rendered is None
                    else (
                        "complete_record"
                        if rendered == item.content
                        else "reduced_excerpt"
                    )
                ),
                "provider_rendered_bytes": (
                    len(rendered.encode("utf-8")) if rendered is not None else 0
                ),
                "provider_rendered_sha256": (
                    hashlib.sha256(rendered.encode("utf-8")).hexdigest()
                    if rendered is not None
                    else None
                ),
                "suppression_reason": suppression_reason,
            }
        )
    return records


def render_repair_source_materialization(
    materialization: PlannerSourceMaterialization | None,
    *,
    rejected_paths: Collection[str] = (),
    compaction_level: int = 0,
    provider_safe: bool = False,
) -> str:
    """Render a repair-only bounded projection of existing source evidence.

    First-pass planning always uses ``render_planner_source_materialization``.
    Repair may shed lower-priority support only after its complete prompt has
    exceeded the fixed bound; internal materialization and provenance remain
    untouched.
    """

    if materialization is None or not materialization.files:
        return ""
    if provider_safe:
        return _render_provider_repair_source_materialization(
            materialization,
            rejected_paths=rejected_paths,
            compaction_level=compaction_level,
        )
    if compaction_level == 0:
        return render_planner_source_materialization(materialization)
    rejected = set(_ordered_unique_paths(rejected_paths))
    omitted = 0
    lines = [
        "## CURRENT SOURCE MATERIALIZATION",
        "Current workspace source below is authoritative evidence.",
        "Exact edits may rely only on supplied source for its exact path and version.",
        "New files may use write_file only when status is new_file_authorized_for_creation.",
    ]
    for item in materialization.files:
        priority = _repair_projection_priority(item, rejected)
        # Level 4 is the required-only fail-closed boundary.  R0/R1 retain
        # their complete evidence; every support class is omitted rather than
        # being misreported as part of the minimum required projection.
        if compaction_level >= 4 and priority not in {"R0", "R1"}:
            continue
        if compaction_level >= 3 and priority == "R5":
            omitted += 1
            continue
        # R2 test/read-only evidence is useful only when an already-recorded
        # structured target can anchor it.  A head excerpt is not grounding.
        metadata_only = compaction_level >= 1 and priority in {"R4", "R5"}
        if compaction_level >= 2 and priority == "R2" and not item.target_hint:
            metadata_only = True
        content = item.content
        reduced = False
        if compaction_level >= 2 and priority in {"R2", "R4"} and content:
            content = _repair_projection_excerpt(content, item.target_hint, 560)
            reduced = content != item.content
        lines.extend(
            [
                f"### {item.relative_path}",
                f"status: {item.status}",
                f"version_identity: {item.version_identity or '(none)'}",
                f"content_hash: {item.content_hash or '(none)'}",
            ]
        )
        if metadata_only:
            lines.extend(
                [
                    "repair_projection: metadata_only",
                    (
                        "omission_reason: metadata_only_no_repair_evidence"
                        if priority == "R2" and not item.target_hint
                        else f"omission_reason: lower_priority_support_{priority}"
                    ),
                ]
            )
            continue
        lines.extend(
            [
                "visible_lines: "
                + (
                    f"{item.start_line}-{item.end_line}"
                    if item.start_line is not None
                    else "(none)"
                ),
                *_visible_span_lines(item),
                f"target_hint: {item.target_hint or '(none)'}",
                f"target_included: {str(item.target_included).lower()}",
                f"selection_strategy: {item.selection_strategy or '(none)'}",
                f"truncated: {str(item.truncated).lower()}",
                (
                    "repair_projection: repair_evidence_centered"
                    if reduced and priority == "R2"
                    else (
                        "repair_projection: reduced_excerpt"
                        if reduced
                        else "repair_projection: full_excerpt"
                    )
                ),
            ]
        )
        lines.extend(["content:", content or "(not supplied)"])
    if omitted and compaction_level < 4:
        lines.append(
            f"{omitted} lower-priority supporting source records omitted to preserve bounded target evidence."
        )
    return "\n".join(lines)


def _render_provider_repair_source_materialization(
    materialization: PlannerSourceMaterialization,
    *,
    rejected_paths: Collection[str],
    compaction_level: int,
) -> str:
    """Compact repair projection with the same provider-safe field boundary."""

    from app.services.orchestration.planning.semantic_target_inventory import (
        build_semantic_target_inventory,
    )

    inventory = build_semantic_target_inventory(materialization)
    handles = {handle.path: handle for handle in inventory.handles}
    rejected = set(_ordered_unique_paths(rejected_paths))
    omitted = 0
    lines = [
        "## CURRENT SOURCE MATERIALIZATION",
        "Current bounded workspace source below is authoritative planning evidence.",
        "Use listed Orchestrator-issued target IDs only; selector internals are not provider data.",
        "Legacy old/new remains available when no target ID is listed.",
    ]
    if inventory.handles:
        lines.insert(
            3,
            "A target_id's `new` replaces only its target_region_text (JSON string), not "
            "the file or function; for changes outside it, use another grounded operation.",
        )
    for item in materialization.files:
        priority = _repair_projection_priority(item, rejected)
        if compaction_level >= 4 and priority not in {"R0", "R1"}:
            continue
        if compaction_level >= 3 and priority == "R5":
            omitted += 1
            continue
        metadata_only = compaction_level >= 1 and priority in {"R4", "R5"}
        if compaction_level >= 2 and priority == "R2" and not item.target_hint:
            metadata_only = True
        content = item.content
        reduced = False
        if compaction_level >= 2 and priority in {"R2", "R4"} and content:
            content = _repair_projection_excerpt(content, item.target_hint, 560)
            reduced = content != item.content
        handle = handles.get(item.relative_path)
        record_lines = [
            f"### {item.relative_path}",
            f"status: {item.status}",
            f"expected: {str(item.expected).lower()}",
            f"truncated: {str(item.truncated).lower()}",
        ]
        if handle is not None:
            record_lines.extend(handle.provider_disclosure_lines())
        lines.extend(record_lines)
        if metadata_only:
            lines.append("repair_projection: metadata_only")
            continue
        lines.extend(
            [
                (
                    "repair_projection: repair_evidence_centered"
                    if reduced and priority == "R2"
                    else (
                        "repair_projection: reduced_excerpt"
                        if reduced
                        else "repair_projection: full_excerpt"
                    )
                ),
                "content:",
                content or "(not supplied)",
            ]
        )
    if omitted and compaction_level < 4:
        lines.append(
            f"{omitted} lower-priority supporting source records omitted to preserve bounded target evidence."
        )
    return "\n".join(lines)


def _repair_projection_priority(
    item: MaterializedSourceFile, rejected_paths: set[str]
) -> str:
    # A rejected mutating operation is runtime authority.  It must outrank
    # task-derived hint materialization, including when no target was found.
    if item.relative_path in rejected_paths:
        return "R0"
    if item.expected and item.priority == "P0":
        return "R1"
    if item.expected and item.status != SOURCE_STATUS_NEW:
        return "R2"
    if item.status == SOURCE_STATUS_NEW and item.creation_authorized:
        return "R3"
    if not item.expected and item.target_included:
        return "R4"
    return "R5"


def repair_projection_required_records(
    materialization: PlannerSourceMaterialization | None,
    rejected_paths: Collection[str] = (),
) -> list[tuple[MaterializedSourceFile, str]]:
    """Return deterministic R0/R1 records required by a repair projection."""

    if materialization is None:
        return []
    rejected = set(_ordered_unique_paths(rejected_paths))
    return [
        (item, priority)
        for item in materialization.files
        if (priority := _repair_projection_priority(item, rejected)) in {"R0", "R1"}
    ]


def _repair_projection_excerpt(
    content: str, hint: str | None, maximum_bytes: int
) -> str:
    """Shorten support evidence on UTF-8 boundaries, centred on its target hint."""

    encoded = content.encode("utf-8")
    if len(encoded) <= maximum_bytes:
        return content
    hint_bytes = (hint or "").encode("utf-8")
    match = encoded.find(hint_bytes) if hint_bytes else -1
    if match < 0:
        # Callers must turn no-evidence R2 records into metadata-only.  Keep
        # this defensive branch honest for R4 callers too: no generic head
        # excerpt may be represented as repair evidence.
        return ""
    start = max(0, match - maximum_bytes // 2)
    end = min(len(encoded), start + maximum_bytes)
    start = _utf8_start(encoded, start)
    end = _utf8_end(encoded, end)
    body = encoded[start:end].decode("utf-8")
    return (
        ("... [truncated]\n" if start else "")
        + body
        + ("\n... [truncated]" if end < len(encoded) else "")
    )


def _utf8_start(encoded: bytes, position: int) -> int:
    while position < len(encoded) and position > 0 and encoded[position] & 0xC0 == 0x80:
        position += 1
    return position


def _utf8_end(encoded: bytes, position: int) -> int:
    position = min(position, len(encoded))
    while position > 0 and position < len(encoded) and encoded[position] & 0xC0 == 0x80:
        position -= 1
    return position


def plan_source_materialization_paths(plan: Any) -> set[str]:
    """Return concrete source-like file write targets from a plan."""

    if not isinstance(plan, list):
        return set()

    paths: set[str] = set()
    for step in plan:
        if not isinstance(step, dict):
            continue
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "") not in {
                "write_file",
                "append_file",
                "replace_in_file",
            }:
                continue
            path_text = strip_current_directory_prefix(
                str(operation.get("path") or "").strip().rstrip("/")
            )
            if not path_text:
                continue
            path = Path(path_text)
            if path.suffix.lower() not in SOURCE_MATERIALIZATION_EXTENSIONS:
                continue
            paths.add(path.as_posix())
    return paths


def repair_removed_source_materialization(
    previous_plan: Any, repaired_plan: Any
) -> list[str]:
    previous_source_paths = plan_source_materialization_paths(previous_plan)
    if not previous_source_paths:
        return []
    repaired_source_paths = plan_source_materialization_paths(repaired_plan)
    if repaired_source_paths:
        return []
    return sorted(previous_source_paths)


def top_level_package_roots(project_dir: Path) -> set[str]:
    roots: set[str] = set()
    try:
        for child in project_dir.iterdir():
            if (
                child.is_dir()
                and child.name not in {"tests", "test", "__pycache__"}
                and (child / "__init__.py").exists()
            ):
                roots.add(child.name)
    except OSError:
        return roots
    return roots


def is_concrete_source_materialization_path(path_text: str, project_dir: Path) -> bool:
    normalized = strip_current_directory_prefix(
        str(path_text or "").strip().rstrip("/")
    )
    if not normalized:
        return False
    path = Path(normalized)
    parts = path.parts
    if not parts or parts[0] in {"tests", "test"}:
        return False
    if path.suffix.lower() not in IMPLEMENTATION_SOURCE_EXTENSIONS:
        return False
    if parts[0] == "src" and len(parts) > 1:
        return True
    return parts[0] in top_level_package_roots(project_dir)


def plan_has_concrete_source_materialization(
    plan: Any,
    project_dir: Path,
    *,
    authoritative_source_paths: Collection[str] | None = None,
) -> bool:
    """Return whether a plan writes a concrete implementation source file.

    A registered planner contract may name a source file that is intentionally
    absent from a fresh runtime workspace. Such a path is accepted only when a
    structured file operation targets that exact relative contract path; the
    ordinary project/package-root guard remains the default for legacy plans.
    """

    if not isinstance(plan, list):
        return False

    def safe_relative_path(path_text: Any) -> str:
        raw_path = str(path_text or "").strip().replace("\\", "/")
        parsed_path = Path(raw_path)
        if not raw_path or parsed_path.is_absolute() or ".." in parsed_path.parts:
            return ""
        return strip_current_directory_prefix(raw_path.rstrip("/"))

    contract_paths = {
        normalized
        for raw_path in (authoritative_source_paths or ())
        for normalized in [safe_relative_path(raw_path)]
        if normalized
        and Path(normalized).suffix.lower() in IMPLEMENTATION_SOURCE_EXTENSIONS
        and Path(normalized).parts[0] not in {"test", "tests"}
    }
    for step in plan:
        if not isinstance(step, dict):
            continue
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "") not in {
                "write_file",
                "append_file",
                "replace_in_file",
            }:
                continue
            operation_path = str(operation.get("path") or "")
            normalized_operation_path = safe_relative_path(operation_path)
            if normalized_operation_path in contract_paths or (
                is_concrete_source_materialization_path(
                    operation_path,
                    project_dir,
                )
            ):
                return True
    return False


def repair_context_requires_source_materialization(
    *,
    execution_profile: str | None,
    reason: str = "",
    rejection_reasons: list[str] | None = None,
) -> bool:
    if str(execution_profile or "") not in {"implementation", "full_lifecycle"}:
        return False
    text = "\n".join(
        [str(reason or "")] + [str(item or "") for item in (rejection_reasons or [])]
    ).lower()
    return any(marker in text for marker in SOURCE_MATERIALIZATION_REPAIR_MARKERS)
