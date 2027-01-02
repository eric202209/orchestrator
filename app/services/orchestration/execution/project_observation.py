"""Read-only looks at project files: one search, one bounded read.

Used by the iterative executor and by Discovery. Nothing here changes a file,
runs project code or asks a model.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.config import settings
from app.services.workspace.workspace_paths import HYDRATION_EXCLUDED_NAMES

MAX_DISCOVERY_QUERY_CHARS = 256
MAX_DISCOVERY_PATH_CHARS = 256
MAX_SEARCH_RESULTS = 20
MAX_OBSERVATION_BYTES = 8192
MAX_FILE_BYTES = 4096
MAX_FILE_LINES = 200
MAX_SNIPPET_CHARS = 240
DISCOVERY_PATH_MISSING = "discovery_path_missing"
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_COMMAND_SYNTAX_RE = re.compile(r"(?:&&|\|\||;|\$\(|`|[<>])")
_SEARCH_LINE_RE = re.compile(r"^(.+?):([0-9]+):(.*)$")

# Describes the structure of an already admitted open file, and says how complete
# the description is.
OutlineReader = Callable[[int, str, os.stat_result], tuple[str | None, str]]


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


def validate_query(value: Any) -> str:
    if not isinstance(value, str):
        raise DiscoveryContractError("discovery_query_invalid")
    query = value.strip()
    if not query or len(query) > MAX_DISCOVERY_QUERY_CHARS:
        raise DiscoveryContractError("discovery_query_bound_exceeded")
    if _CONTROL_RE.search(query) or _COMMAND_SYNTAX_RE.search(query):
        raise DiscoveryContractError("discovery_query_command_syntax")
    return query


def validate_declared_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_DISCOVERY_PATH_CHARS:
        raise DiscoveryContractError("discovery_path_bound_exceeded")
    import app.services.orchestration.validation.path_authority as path_authority

    try:
        return path_authority.declare(value).value
    except (path_authority.PathAuthorityError, TypeError, ValueError) as exc:
        raise DiscoveryContractError("discovery_path_unsafe") from exc


def validate_search_scope(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_DISCOVERY_PATH_CHARS:
        raise DiscoveryContractError("discovery_path_bound_exceeded")
    # A search scope is read-only orientation, never a declared mutation path.
    if value == ".":
        return value
    normalized = value.rstrip("/")
    if not normalized:
        raise DiscoveryContractError("discovery_path_unsafe")
    return validate_declared_path(normalized)


def observe_entry(root: Path, relative_path: str, *, require_file: bool = False) -> Any:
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
            observe_entry(root, relative_path, require_file=require_file)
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
        normalized_path = validate_declared_path(relative_path)
        observe_entry(root, normalized_path, require_file=True)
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
                snippet=bounded_text(snippet, MAX_SNIPPET_CHARS),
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


def _execute_read_file(
    root: Path, request: DiscoveryRequest, outline: OutlineReader | None
) -> DiscoveryObservation:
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
        if outline is not None:
            structural_outline, structural_outline_status = outline(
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


def bounded_text(value: Any, maximum: int) -> str:
    text = str(value or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= maximum:
        return text
    end = maximum
    while end > 0 and (encoded[end] & 0xC0) == 0x80:
        end -= 1
    return encoded[:end].decode("utf-8", errors="ignore")


def execute_discovery_request(
    project_dir: Path,
    request: DiscoveryRequest,
    *,
    outline: OutlineReader | None = None,
) -> DiscoveryObservation:
    root = Path(project_dir).resolve()
    if request.action == "stop":
        return DiscoveryObservation("stop", "stopped", reason="provider_stop")
    if request.action == "search_text":
        return _execute_search(root, request)
    if request.action == "read_file":
        return _execute_read_file(root, request, outline)
    raise DiscoveryContractError("discovery_action_unsupported")
