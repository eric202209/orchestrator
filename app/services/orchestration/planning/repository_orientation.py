"""Provider-free Git-tracked orientation for one bounded discovery action.

Orientation is a *factual advisory* surface: it enumerates Git-tracked,
product-owned relative paths whose path text contains exact task literals, so
the single existing bounded discovery action can choose its scopes and query
with real repository vocabulary visible instead of guessing it.

It is deliberately not a search subsystem.  There is no ranking, no synonym
generation, no embedding, no index, and nothing is persisted: the enumeration
is derived from the Git index for the current request and discarded with it.
Visibility here grants no authority — an oriented path is never ``expected``,
never ``creation_authorized``, and never enters an APA.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ORIENTATION_BYTE_BUDGET = 3072
# Keep the adversarial candidate visible as the tracked product set grows; the
# byte budget remains the hard upper bound on the advisory block.
ORIENTATION_PATH_LIMIT = 48
ORIENTATION_MIN_LITERAL_CHARS = 4
ORIENTATION_MAX_LITERALS = 24
ORIENTATION_GIT_TIMEOUT_SECONDS = 15

# OI-A bounded one-hop reverse-import facts (Discovery orientation only).  They
# live inside the bounded 48-path / 3,072-byte envelope: at most
# IMPORT_NEIGHBOR_RESERVED_SLOTS entries and IMPORT_NEIGHBOR_BYTE_BUDGET bytes,
# so lexical orientation keeps at least the remaining slots and bytes.  An
# anchor whose non-test static fan-in exceeds IMPORT_NEIGHBOR_FANIN_CAP adds
# nothing (no partial subset of a hub's importers is ever shown).
IMPORT_NEIGHBOR_RESERVED_SLOTS = 4
IMPORT_NEIGHBOR_BYTE_BUDGET = 512
IMPORT_NEIGHBOR_FANIN_CAP = 10
IMPORT_NEIGHBOR_MAX_HOPS = 1
IMPORT_FACTS_HEADER = (
    "STATIC IMPORT FACTS (one hop: Git-tracked non-test files that import a "
    "listed path)"
)

ORIENTATION_SCOPE_TRACKED = "git-tracked"
ORIENTATION_SCOPE_WORKSPACE = "workspace-listing"
ORIENTATION_SCOPE_UNAVAILABLE = "unavailable"

ORIENTATION_UNAVAILABLE_NOT_GIT = "project_is_not_a_git_work_tree"
ORIENTATION_UNAVAILABLE_NO_CANDIDATES = "no_tracked_path_matched_a_task_literal"
ORIENTATION_UNAVAILABLE_WORKSPACE_UNLISTABLE = "workspace_listing_unavailable"
ORIENTATION_UNAVAILABLE_WORKSPACE_EMPTY = "no_workspace_product_path_observed"

# P42-V17-K non-Git Discovery fallback walk bounds.  Emitted paths and bytes
# stay bounded by ORIENTATION_PATH_LIMIT / ORIENTATION_BYTE_BUDGET above.
WORKSPACE_LISTING_MAX_DEPTH = 4
WORKSPACE_LISTING_MAX_DIR_ENTRIES = 512
WORKSPACE_LISTING_MAX_VISITED = 4096

_GIT_SYMLINK_MODE = "120000"
_GIT_GITLINK_MODE = "160000"

_LITERAL_SPLIT_RE = re.compile(r"[^a-z0-9]+")

# Ordinary English prose words only.  This list must never acquire repository,
# task, or domain vocabulary: the rule has to stay task-agnostic.
_ORIENTATION_STOPWORDS = frozenset(
    """
    about above after again against also although always among another any anything
    because been before behind being below beside between both cannot could does
    doing done down during each either else enough even ever every everything from
    further have having here herself himself into itself just keep keeps kept like
    made make makes many might more most much must myself neither never next nothing
    once only onto other others ought over rather same shall should since
    some something such than that their them themselves then there these they thing
    things this those though through thus toward under until upon very were what
    when where whether which while whom whose will with within without would your
    yours yourself
    """.split()
)


@dataclass(frozen=True)
class RepositoryOrientation:
    """One bounded, request-local, advisory tracked-path candidate surface."""

    available: bool
    scope: str
    entries_shown: int
    entries_total: int
    truncated: bool
    bytes_used: int
    byte_budget: int
    paths: tuple[str, ...] = ()
    unavailable_reason: str | None = None
    # ``(importer, anchor)`` facts; populated only when Discovery requests them.
    import_neighbors: tuple[tuple[str, str], ...] = ()
    import_neighbors_requested: bool = False
    lexical_bytes_used: int = 0
    import_neighbor_bytes_used: int = 0
    import_anchors_suppressed_by_fanin: int = 0
    import_anchors_skipped_for_room: int = 0

    def as_details(self) -> dict[str, object]:
        details: dict[str, object] = {
            "orientation_available": self.available,
            "orientation_scope": self.scope,
            "orientation_entries_shown": self.entries_shown,
            "orientation_entries_total": self.entries_total,
            "orientation_truncated": self.truncated,
            "orientation_bytes_used": self.bytes_used,
            "orientation_byte_budget": self.byte_budget,
            "orientation_unavailable_reason": self.unavailable_reason,
        }
        if self.import_neighbors_requested:
            details.update(
                orientation_lexical_bytes_used=self.lexical_bytes_used,
                orientation_import_neighbors_shown=len(self.import_neighbors),
                orientation_import_neighbor_bytes_used=self.import_neighbor_bytes_used,
                orientation_import_anchors_suppressed_by_fanin=(
                    self.import_anchors_suppressed_by_fanin
                ),
                orientation_import_anchors_skipped_for_room=(
                    self.import_anchors_skipped_for_room
                ),
            )
        return details

    def as_provider_advisory(self) -> dict[str, object]:
        """Return ``as_details`` plus the already-bounded candidate paths.

        ``as_details`` is the event-detail projection and deliberately carries
        counters only.  A provider that must choose one bounded query or one
        inspection needs the path names those counters describe, exactly as the
        older discovery seam already renders them.  The path list is the same
        tuple the derivation already bounded by ``ORIENTATION_PATH_LIMIT`` and
        ``ORIENTATION_BYTE_BUDGET``; nothing here re-derives or re-bounds it,
        and visibility still grants no authority.
        """

        return {**self.as_details(), "paths": list(self.paths)}


def _unavailable(reason: str) -> RepositoryOrientation:
    return RepositoryOrientation(
        available=False,
        scope=ORIENTATION_SCOPE_UNAVAILABLE,
        entries_shown=0,
        entries_total=0,
        truncated=False,
        bytes_used=0,
        byte_budget=ORIENTATION_BYTE_BUDGET,
        unavailable_reason=reason,
    )


def orientation_task_literals(task_description: str) -> tuple[str, ...]:
    """Split task text into deterministic exact literals, in first-seen order.

    Mechanical normalization only: lowercasing and punctuation splitting, which
    is what turns ``success-rate`` into ``success`` / ``rate`` and
    ``failure-only`` into ``failure``.  No stemming, no synonyms, no ranking.
    """

    literals: list[str] = []
    for token in _LITERAL_SPLIT_RE.split(str(task_description or "").lower()):
        if len(token) < ORIENTATION_MIN_LITERAL_CHARS or token.isdigit():
            continue
        if token in _ORIENTATION_STOPWORDS or token in literals:
            continue
        literals.append(token)
        if len(literals) >= ORIENTATION_MAX_LITERALS:
            break
    return tuple(literals)


def tracked_product_paths(project_dir: Path) -> tuple[str, ...] | None:
    """Enumerate Git-tracked, product-owned relative paths, or ``None``.

    ``None`` means the project is not a readable Git work tree.  There is no
    filesystem-crawler fallback by design.  Symlink and gitlink index entries
    are dropped from the index metadata itself, so no path outside existing
    ownership policy can become a candidate.
    """

    # Imported lazily: `app.services.orchestration.validation` is part of an
    # existing import cycle with planning, exactly as read_only_discovery does.
    import app.services.orchestration.validation.path_authority as path_authority

    try:
        completed = subprocess.run(
            ["git", "ls-files", "-s", "-z"],
            cwd=str(project_dir),
            capture_output=True,
            shell=False,
            timeout=ORIENTATION_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None

    paths: list[str] = []
    for record in completed.stdout.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_path = record.partition(b"\t")
        if not separator:
            continue
        mode = metadata.split(b" ", 1)[0].decode("ascii", errors="replace")
        if mode in (_GIT_SYMLINK_MODE, _GIT_GITLINK_MODE):
            continue
        try:
            canonical = path_authority.declare(raw_path.decode("utf-8"))
        except (path_authority.PathAuthorityError, TypeError, ValueError):
            continue
        except UnicodeDecodeError:
            continue
        trust = path_authority.classify_trust(canonical)
        if trust is not path_authority.TrustClass.PRODUCT:
            continue
        paths.append(canonical.value)
    return tuple(sorted(dict.fromkeys(paths)))


def _confirmed_not_git_work_tree(project_dir: Path) -> bool:
    """True only when ``project_dir`` is positively not inside a Git work tree.

    A failing ``git ls-files`` alone is not enough: a real repository can fail
    for unrelated reasons, and those must not be masked by a workspace listing.
    """

    try:
        os.lstat(project_dir / ".git")
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(project_dir),
            capture_output=True,
            shell=False,
            timeout=ORIENTATION_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode != 0


def _ignored_by_enclosing_git_checkout(project_dir: Path) -> bool:
    """True only when an enclosing checkout positively disowns ``project_dir``.

    P42-V17-O: a non-Git runtime workspace copied under ``runtime/tasks/`` sits
    inside the Orchestrator checkout, which ignores ``/runtime/``.  Git commands
    there resolve to the Orchestrator repository, which is not the project's
    repository.  A workspace with its own ``.git`` entry (a nested repository or
    a Git-backed runtime worktree) is never disowned here, and an ordinary
    subdirectory of a Git project is not ignored by that project, so both keep
    Git-tracked orientation.  Any Git error keeps the existing behavior.
    """

    try:
        os.lstat(project_dir / ".git")
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        completed = subprocess.run(
            ["git", "check-ignore", "-q", "--", "."],
            cwd=str(project_dir),
            capture_output=True,
            shell=False,
            timeout=ORIENTATION_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def workspace_product_paths(project_dir: Path) -> tuple[str, ...] | None:
    """Bounded, deterministic workspace-relative listing for non-Git projects.

    Entries are ``lstat``-ed only; symlinks, special files and hidden
    (dot-prefixed) segments are never emitted or traversed.  Every emitted
    value passes ``path_authority.declare`` and is classified ``PRODUCT``.
    Directories are emitted with a trailing ``/``, in breadth-first order with
    names sorted inside each directory, so shallow entries survive truncation.  A directory with more than
    ``WORKSPACE_LISTING_MAX_DIR_ENTRIES`` entries is omitted whole, and the walk
    stops before exceeding ``WORKSPACE_LISTING_MAX_VISITED`` entries, so the
    result never depends on filesystem enumeration order.  ``None`` means the
    root is not a listable real directory.
    """

    import app.services.orchestration.validation.path_authority as path_authority

    try:
        if not stat.S_ISDIR(os.lstat(project_dir).st_mode):
            return None
    except OSError:
        return None

    paths: list[str] = []
    visited = 0
    queue: list[tuple[Path, tuple[str, ...]]] = [(Path(project_dir), ())]
    while queue:
        directory, prefix = queue.pop(0)
        try:
            with os.scandir(directory) as iterator:
                names: list[str] = []
                for entry in iterator:
                    names.append(entry.name)
                    if len(names) > WORKSPACE_LISTING_MAX_DIR_ENTRIES:
                        break
        except OSError:
            if not prefix:
                return None
            continue
        if len(names) > WORKSPACE_LISTING_MAX_DIR_ENTRIES:
            continue
        if visited + len(names) > WORKSPACE_LISTING_MAX_VISITED:
            break
        visited += len(names)
        for name in sorted(names):
            if name.startswith("."):
                continue
            segments = (*prefix, name)
            try:
                canonical = path_authority.declare("/".join(segments))
            except (path_authority.PathAuthorityError, TypeError, ValueError):
                continue
            if (
                path_authority.classify_trust(canonical)
                is not path_authority.TrustClass.PRODUCT
            ):
                continue
            child = directory / name
            try:
                mode = os.lstat(child).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode):
                paths.append(canonical.value)
            elif stat.S_ISDIR(mode):
                paths.append(f"{canonical.value}/")
                if len(segments) < WORKSPACE_LISTING_MAX_DEPTH:
                    queue.append((child, segments))
    return tuple(paths)


def product_path_listing(
    project_dir: Path, *, non_git_workspace_fallback: bool = False
) -> tuple[tuple[str, ...], str, str | None]:
    """Return ``(paths, scope, unavailable_reason)`` for the admitted workspace."""

    tracked = tracked_product_paths(project_dir)
    disowned = (
        non_git_workspace_fallback
        and tracked == ()
        and _ignored_by_enclosing_git_checkout(project_dir)
    )
    if tracked is not None and not disowned:
        return tracked, ORIENTATION_SCOPE_TRACKED, None
    if not disowned and (
        not non_git_workspace_fallback or not _confirmed_not_git_work_tree(project_dir)
    ):
        return (), ORIENTATION_SCOPE_UNAVAILABLE, ORIENTATION_UNAVAILABLE_NOT_GIT
    listed = workspace_product_paths(project_dir)
    if not listed:
        return (
            (),
            ORIENTATION_SCOPE_UNAVAILABLE,
            (
                ORIENTATION_UNAVAILABLE_WORKSPACE_UNLISTABLE
                if listed is None
                else ORIENTATION_UNAVAILABLE_WORKSPACE_EMPTY
            ),
        )
    return listed, ORIENTATION_SCOPE_WORKSPACE, None


def derive_repository_orientation(
    project_dir: Path,
    task_description: str,
    *,
    explicit_paths: Iterable[str] = (),
    excluded_path_prefixes: Iterable[str] = (),
    include_import_neighbors: bool = False,
    non_git_workspace_fallback: bool = False,
) -> RepositoryOrientation:
    """Derive the advisory candidate surface for the current request only.

    Excluded prefixes are applied before candidate ordering and truncation so
    a caller's narrower read scope receives the same deterministic budget as
    the full repository surface.

    ``include_import_neighbors`` adds bounded one-hop reverse-import facts for
    shown lexical anchors (see ``_with_import_neighbors``).  The lexical
    derivation above it is unchanged either way.

    ``non_git_workspace_fallback`` (P42-V17-K, Discovery only) substitutes the
    bounded ``workspace_product_paths`` listing when the project is confirmed
    not to be a Git work tree.  Listed paths that match no task literal still
    follow the lexical matches inside the same budget, and import neighbors
    are not derived for this scope.  Git-tracked orientation is unchanged.
    P42-V17-O: the same fallback applies when an enclosing checkout tracks
    nothing under the project and ignores it (see
    ``_ignored_by_enclosing_git_checkout``).
    """

    tracked, scope, unavailable_reason = product_path_listing(
        Path(project_dir), non_git_workspace_fallback=non_git_workspace_fallback
    )
    if unavailable_reason is not None:
        return _unavailable(unavailable_reason)
    if scope == ORIENTATION_SCOPE_WORKSPACE:
        include_import_neighbors = False
    excluded_prefixes = tuple(
        prefix
        for prefix in excluded_path_prefixes
        if isinstance(prefix, str) and prefix
    )
    scoped_tracked = tuple(
        value
        for value in tracked
        if not any(value.startswith(prefix) for prefix in excluded_prefixes)
    )
    tracked_set = set(scoped_tracked)
    lowered = [(value, value.lower()) for value in scoped_tracked]

    candidates: list[str] = []
    seen: set[str] = set()

    def _append(value: str) -> None:
        if value not in seen:
            seen.add(value)
            candidates.append(value)

    # Paths the task or contract already names legitimately stay first; their
    # existing authority is unchanged and orientation never downgrades it.
    for value in explicit_paths:
        if isinstance(value, str) and value in tracked_set:
            _append(value)

    groups: list[tuple[int, str, list[str]]] = []
    for literal in orientation_task_literals(task_description):
        matches = [value for value, low in lowered if literal in low]
        if not matches:
            continue
        groups.append((len(matches), literal, matches))
    # Most selective literal first; ties broken lexically. This is a bounded
    # deterministic ordering, not a relevance ranking.
    groups.sort(key=lambda group: (group[0], group[1]))
    for _, _, matches in groups:
        for value in matches:
            _append(value)
    if scope == ORIENTATION_SCOPE_WORKSPACE:
        for value in scoped_tracked:
            _append(value)

    if not candidates:
        return _unavailable(ORIENTATION_UNAVAILABLE_NO_CANDIDATES)

    shown: list[str] = []
    bytes_used = 0
    for value in candidates:
        cost = len(f"- {value}\n".encode("utf-8"))
        if len(shown) >= ORIENTATION_PATH_LIMIT:
            break
        if bytes_used + cost > ORIENTATION_BYTE_BUDGET:
            break
        shown.append(value)
        bytes_used += cost

    neighbors: tuple[tuple[str, str], ...] = ()
    neighbor_bytes = suppressed = skipped = 0
    lexical_bytes = bytes_used
    if include_import_neighbors and shown:
        shown, lexical_bytes, neighbors, neighbor_bytes, suppressed, skipped = (
            _with_import_neighbors(Path(project_dir), scoped_tracked, shown)
        )

    return RepositoryOrientation(
        available=bool(shown),
        scope=scope,
        entries_shown=len(shown),
        entries_total=len(candidates),
        truncated=len(shown) < len(candidates),
        bytes_used=lexical_bytes + neighbor_bytes,
        byte_budget=ORIENTATION_BYTE_BUDGET,
        paths=tuple(shown),
        unavailable_reason=None if shown else ORIENTATION_UNAVAILABLE_NO_CANDIDATES,
        import_neighbors=neighbors,
        import_neighbors_requested=include_import_neighbors,
        lexical_bytes_used=lexical_bytes,
        import_neighbor_bytes_used=neighbor_bytes,
        import_anchors_suppressed_by_fanin=suppressed,
        import_anchors_skipped_for_room=skipped,
    )


def _path_line_cost(value: str) -> int:
    return len(f"- {value}\n".encode("utf-8"))


def _import_fact_line(importer: str, anchor: str) -> str:
    return f"- {importer} imports {anchor}"


def _with_import_neighbors(
    project_dir: Path, tracked: tuple[str, ...], shown: list[str]
) -> tuple[list[str], int, tuple[tuple[str, str], ...], int, int, int]:
    """Add bounded one-hop reverse-import facts to already-shown lexical paths.

    Anchors are only eligible non-test source paths inside the guaranteed
    lexical allocation (the first ``ORIENTATION_PATH_LIMIT -
    IMPORT_NEIGHBOR_RESERVED_SLOTS`` shown paths within the lexical byte
    floor), so an anchor is always still shown afterwards.  Order is anchor
    order, then importer path order.  Each anchor's new importers are added
    all-or-nothing; an importer is listed once.  Importers are never anchors.
    """

    # Imported lazily for the same import-cycle reason as tracked_product_paths.
    from app.services.orchestration.planning.orientation_import_facts import (
        is_import_fact_source,
        reverse_import_neighbors,
    )

    lexical_slots = ORIENTATION_PATH_LIMIT - IMPORT_NEIGHBOR_RESERVED_SLOTS
    lexical_byte_floor = ORIENTATION_BYTE_BUDGET - IMPORT_NEIGHBOR_BYTE_BUDGET
    guaranteed: list[str] = []
    used = 0
    for value in shown:
        cost = _path_line_cost(value)
        if len(guaranteed) >= lexical_slots or used + cost > lexical_byte_floor:
            break
        guaranteed.append(value)
        used += cost
    unchanged = (shown, sum(map(_path_line_cost, shown)), (), 0, 0, 0)
    anchors = [value for value in guaranteed if is_import_fact_source(value)]
    if not anchors:
        return unchanged
    fan_in = reverse_import_neighbors(project_dir, tracked, anchors)

    guaranteed_set = set(guaranteed)
    selected: list[tuple[str, str]] = []
    listed: set[str] = set()
    neighbor_bytes = suppressed = skipped = 0
    for anchor in anchors:
        importers = fan_in.get(anchor, ())
        if len(importers) > IMPORT_NEIGHBOR_FANIN_CAP:
            suppressed += 1
            continue
        new = [
            value
            for value in importers
            if value not in guaranteed_set and value not in listed
        ]
        if not new:
            continue
        cost = sum(
            len(f"{_import_fact_line(value, anchor)}\n".encode("utf-8"))
            for value in new
        )
        if (
            len(selected) + len(new) > IMPORT_NEIGHBOR_RESERVED_SLOTS
            or neighbor_bytes + cost > IMPORT_NEIGHBOR_BYTE_BUDGET
        ):
            skipped += 1
            continue
        selected.extend((value, anchor) for value in new)
        listed.update(new)
        neighbor_bytes += cost
    if not selected:
        return (*unchanged[:5], skipped)

    # Unused reserved slots/bytes return to lexical orientation; an importer
    # that was also a lexical path is listed once, as the import fact.
    lexical: list[str] = []
    lexical_bytes = 0
    for value in shown:
        if value in listed:
            continue
        cost = _path_line_cost(value)
        if (
            len(lexical) + len(selected) >= ORIENTATION_PATH_LIMIT
            or lexical_bytes + neighbor_bytes + cost > ORIENTATION_BYTE_BUDGET
        ):
            break
        lexical.append(value)
        lexical_bytes += cost
    return lexical, lexical_bytes, tuple(selected), neighbor_bytes, suppressed, skipped


_TRACKED_ORIENTATION_FOOTER = (
    "These are factual Git-tracked paths only. They are advisory candidates, "
    "not an expected file list: a listed path is not authorized for "
    "creation or mutation, and an omitted path does not mean it is absent "
    "from the repository. Use these names to choose one bounded query and "
    "at most the allowed number of scopes instead of guessing repository "
    "vocabulary; search_text/read_file/stop behavior is unchanged."
)
_WORKSPACE_ORIENTATION_FOOTER = (
    "The project is not a Git repository. These are factual paths observed in "
    "the admitted workspace, relative to its root (a trailing / marks a "
    "directory). They are advisory candidates, not an expected file list: a "
    "listed path is not authorized for creation or mutation, and an omitted "
    "path does not mean it is absent. Discovery paths must be written "
    "relative to the workspace root exactly as listed here; absolute paths "
    "and .. segments are rejected. search_text/read_file/stop behavior is "
    "unchanged."
)


def render_repository_orientation(orientation: RepositoryOrientation | None) -> str:
    """Render the advisory block, or an empty string when unavailable."""

    if orientation is None or not orientation.available or not orientation.paths:
        return ""
    lines = [
        "REPOSITORY ORIENTATION (FACTS ONLY)",
        f"scope={orientation.scope}",
        f"entries_shown={orientation.entries_shown}",
        f"entries_total={orientation.entries_total}",
        f"truncated={'true' if orientation.truncated else 'false'}",
        f"bytes_used={orientation.bytes_used}",
        f"byte_budget={orientation.byte_budget}",
        "",
        *(f"- {value}" for value in orientation.paths),
        *(
            (
                "",
                IMPORT_FACTS_HEADER,
                *(
                    _import_fact_line(importer, anchor)
                    for importer, anchor in orientation.import_neighbors
                ),
            )
            if orientation.import_neighbors
            else ()
        ),
        "",
        (
            _WORKSPACE_ORIENTATION_FOOTER
            if orientation.scope == ORIENTATION_SCOPE_WORKSPACE
            else _TRACKED_ORIENTATION_FOOTER
        ),
        "END REPOSITORY ORIENTATION",
    ]
    return "\n".join(lines)
