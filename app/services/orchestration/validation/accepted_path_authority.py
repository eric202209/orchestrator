"""Accepted Path Authority construction at Plan acceptance (Phase 33C-3).

The single architectural rule this module implements:

.. code-block:: text

    task text and source grounding define the MAXIMUM scope
    the Plan REQUESTS a concrete scope
    Plan Validator GRANTS it, deterministically, only after acceptance
    AcceptedPathAuthority freezes the grant

Nothing here derives authority from a Change Set, from Execution output, from
candidate paths, or from any observation.  Those all happen later and must stay
incapable of granting authority, so ``execution_observed`` and
``change_set_observed`` are not representable at all (see
:class:`~.path_authority.GrantProvenance`).

This module owns the *construction* of the authority; the value object, its
identity, and its serialization live in :mod:`.path_authority` and are not
duplicated here.  Phase 33C-4 reconstructs the persisted record at Execution;
no later candidate, repair, Change Set, or publication stage may treat it as a
new grant source.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping

from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_NEW,
)

from .path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathDeclarationError,
    PathGrant,
    PathGrantError,
    declare,
)

# Statuses at which a Plan is authoritative enough to enter Execution.  This
# mirrors ``CandidateValidationResult.accepted`` and the ``PlanAccepted`` branch
# of ``ValidatorService.validate_plan``; a plan that cannot enter Execution must
# never mint an authority.
ACCEPTED_PLAN_STATUSES = frozenset({"accepted", "warning"})

MAXIMUM_SCOPE_SCHEMA_VERSION = "maximum-scope/1"

# The structured file operations through which an accepted Plan requests
# mutation of an existing source-grounded path.  ``delete_file`` is absent: its
# grant needs an operator deletion declaration as well (P50-CORE-20-R1, see
# ``operator_deletion_declaration``).  ``mkdir`` is absent because grants are
# file-granular and there are no directory grants.
PLAN_MUTATION_OPS = frozenset(
    {"write_file", "append_file", "replace_in_file", "create_file"}
)

# P50-CORE-20-R1: the only source of deletion authority.  A line of the
# persisted operator-authored Task description, on its own:
#
#     Delete: notes/legacy_io.py            (required and authorized)
#     May delete: notes/a.py, notes/b.py    (authorized, not required)
#
# Exact workspace-relative file paths only (backticks or quotes allowed),
# separated by commas or spaces.  Prose such as "delete the legacy module" or
# a path merely mentioned grants nothing.
_DELETION_DECLARATION_RE = re.compile(
    r"^[ \t]*(?P<may>may[ \t]+)?delete[ \t]*:[ \t]*(?P<body>.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_DELETION_PROHIBITION_RE = re.compile(
    r"\b(?:do\s+not|don't|never|must\s+not)\s+(?:delete|remove)\b(?P<rest>[^\n]*)",
    re.IGNORECASE,
)
_DELETION_WILDCARD_CHARS = frozenset("*?[]{}")


@dataclass(frozen=True)
class DeletionDeclaration:
    """Operator deletion authority read from the persisted Task description.

    ``authorized`` may be deleted in the isolated candidate; ``required`` must
    be deleted by the accepted Plan.  ``refusal`` names why a declaration that
    is present grants nothing (ambiguous, contradictory or unsupported).
    """

    authorized: frozenset[str] = frozenset()
    required: frozenset[str] = frozenset()
    refusal: str | None = None


def _deletion_declaration_path(token: str) -> str | None:
    from app.services.workspace.workspace_paths import is_hydration_excluded_path

    text = token.strip().strip("`'\"")
    if (
        not text
        or text.endswith("/")
        or text.startswith("/")
        or any(char in _DELETION_WILDCARD_CHARS for char in text)
    ):
        return None
    try:
        path = declare(strip_current_directory_prefix(text.replace("\\", "/")))
    except PathDeclarationError:
        return None
    parts = PurePosixPath(path.value).parts
    if ".git" in parts or is_hydration_excluded_path(PurePosixPath(path.value)):
        return None
    return path.value


def operator_deletion_declaration(description: Any) -> DeletionDeclaration:
    """Parse the operator's explicit deletion declaration, fail-closed.

    Only the persisted Task description is an input: never the assembled
    prompt, a Plan, a repair answer or repository content.  Any unsupported
    path (directory, wildcard, absolute, traversal, orchestration metadata),
    an empty declaration, or a path the same text also forbids deleting
    refuses the whole declaration.
    """

    text = str(description or "")
    matches = list(_DELETION_DECLARATION_RE.finditer(text))
    if not matches:
        return DeletionDeclaration()
    authorized: set[str] = set()
    required: set[str] = set()
    for match in matches:
        tokens = [item for item in re.split(r"[,\s]+", match.group("body")) if item]
        if not tokens:
            return DeletionDeclaration(refusal="deletion_declaration_empty")
        for token in tokens:
            path = _deletion_declaration_path(token)
            if path is None:
                return DeletionDeclaration(
                    refusal=f"deletion_declaration_path_unsupported:{token[:120]}"
                )
            authorized.add(path)
            if not match.group("may"):
                required.add(path)
    declared_text = text
    for match in reversed(matches):
        declared_text = declared_text[: match.start()] + declared_text[match.end() :]
    for prohibition in _DELETION_PROHIBITION_RE.finditer(declared_text):
        rest = prohibition.group("rest")
        if any(
            re.search(rf"(?<![\w./-]){re.escape(p)}(?![\w/-])", rest)
            for p in authorized
        ):
            return DeletionDeclaration(refusal="deletion_declaration_contradicted")
    return DeletionDeclaration(
        authorized=frozenset(authorized), required=frozenset(required)
    )


def plan_deletion_paths(plan: Any) -> set[str]:
    """Paths the Plan requests a canonical ``delete_file`` operation on."""

    return {
        _normalized_plan_path(operation.get("path"))
        for step in plan or []
        if isinstance(step, Mapping)
        for operation in step.get("ops") or []
        if isinstance(operation, Mapping)
        and str(operation.get("op") or "").strip() == "delete_file"
        and _normalized_plan_path(operation.get("path"))
    }


def _canonical_json(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def plan_identity_text(plan: Any) -> str:
    """Canonical in-memory identity text for an accepted Plan.

    This is the *single* plan-identity authority in the system.  It was
    extracted verbatim from ``completion_coordinator._completion_plan_identity``,
    which now delegates here, so there is exactly one canonical serialization
    rather than two competing notions of "the same plan".
    """

    return json.dumps(plan, sort_keys=True, separators=(",", ":"))


def accepted_plan_identity(plan: Any) -> str:
    """Digest of :func:`plan_identity_text`.

    ``AcceptedPathAuthority`` bounds identity fields to 1024 characters, and the
    canonical plan text is routinely far longer, so the authority binds the
    digest of that same canonical text.  It is the same equivalence class, not a
    second notion of plan identity: two plans share this digest exactly when
    they share :func:`plan_identity_text`.
    """

    try:
        text = plan_identity_text(plan)
    except (TypeError, ValueError) as exc:
        raise PathGrantError(
            "accepted_plan_identity_invalid",
            f"plan is not canonically serializable: {exc}",
        ) from exc
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalized_plan_path(value: Any) -> str:
    """Normalize a plan-declared path exactly as existing plan validation does."""

    return strip_current_directory_prefix(str(value or "").strip().replace("\\", "/"))


def plan_mutation_paths(plan: Any) -> set[str]:
    """Paths the Plan requests a mutating structured file operation on."""

    paths: set[str] = set()
    for step in plan or []:
        if not isinstance(step, Mapping):
            continue
        for operation in step.get("ops") or []:
            if not isinstance(operation, Mapping):
                continue
            if str(operation.get("op") or "").strip() not in PLAN_MUTATION_OPS:
                continue
            path = _normalized_plan_path(operation.get("path"))
            if path:
                paths.add(path)
    return paths


def _source_grounding_scope(source_materialization: Any) -> list[dict[str, Any]]:
    entries = [
        {
            "path": str(getattr(item, "relative_path", "") or ""),
            "status": str(getattr(item, "status", "") or ""),
            "creation_authorized": bool(getattr(item, "creation_authorized", False)),
            "content_hash": getattr(item, "content_hash", None) or None,
        }
        for item in getattr(source_materialization, "files", ()) or ()
    ]
    entries.sort(key=lambda entry: (entry["path"], entry["status"]))
    return entries


def maximum_scope_digest(
    *,
    task_explicit_scope_paths: Iterable[Any],
    source_materialization: Any,
) -> str:
    """Deterministic digest of the maximum scope immediately before acceptance.

    Included: the operator's explicit task scope paths, and one record per
    source-grounding fact carrying its path, status, creation eligibility, and
    source-grounding content hash.  Deliberately excluded: timestamps, inode and
    device identity, ``version_identity`` (which is ``dev:ino:size:mtime_ns`` and
    therefore not stable across workspace re-hydration), object reprs, and any
    Python set or dict ordering — the payload is sorted and canonically
    serialized before hashing.

    The digest is audit evidence about the bound.  It is deliberately not part
    of ``authority_identity``, which binds only what was actually granted.
    """

    payload = {
        "schema_version": MAXIMUM_SCOPE_SCHEMA_VERSION,
        "task_explicit_scope_paths": sorted(
            {str(path) for path in (task_explicit_scope_paths or ()) if str(path)}
        ),
        "source_grounding": _source_grounding_scope(source_materialization),
    }
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _provenance_for(
    relative_path: str,
    grant_class: GrantClass,
    task_explicit_scope_paths: set[str],
) -> GrantProvenance:
    """Answer "who is the immediate semantic source of this grant?".

    Precedence, documented and pinned by test:

    1. the operator named the path in the task's explicit hard scope;
    2. the accepted Plan requested this concrete operation and the validator
       granted it within the maximum;
    3. deterministic source materialization alone established the path.

    A single grant is never encoded with a compound value; the
    existing-versus-creation distinction is carried by the grant class and is
    not duplicated in provenance.
    """

    if (
        relative_path in task_explicit_scope_paths
        # A deletion grant exists only through the operator's own declaration.
        or grant_class is GrantClass.DELETION_AUTHORIZED
    ):
        return GrantProvenance.TASK_EXPLICIT_SCOPE
    if grant_class in {GrantClass.EXISTING_MUTABLE, GrantClass.CREATION_AUTHORIZED}:
        return GrantProvenance.ACCEPTED_PLAN
    return GrantProvenance.SOURCE_GROUNDING


def _complete_record(item: Any) -> bool:
    """Whether a record's ``content_hash`` is also its whole-file hash."""

    content = getattr(item, "content", None)
    return (
        isinstance(content, str)
        and not getattr(item, "truncated", False)
        and getattr(item, "full_source_bytes", None) == len(content.encode("utf-8"))
    )


def build_accepted_path_authority(
    *,
    plan: Any,
    source_materialization: Any,
    task_explicit_scope_paths: Iterable[Any] = (),
    creation_requested_paths: Iterable[Any] = (),
    accepted_creation_paths: Iterable[Any] = (),
    accepted_existing_mutation_paths: Iterable[Any] = (),
    existing_source_hashes: Mapping[str, str] | None = None,
    deletion_authorized_paths: Iterable[Any] = (),
) -> tuple[AcceptedPathAuthority, tuple[str, ...]]:
    """Freeze the grant an accepted Plan carries.

    Returns the authority plus the bounded list of candidate paths that could
    not be lexically declared.  An undeclarable path is **not** granted: absence
    of a grant is denial, which is the fail-closed default.

    Grant construction, entirely from facts that already exist at acceptance:

    ``existing_mutable``
        the record is source-grounded ``SOURCE_STATUS_EXISTING`` **and** the
        accepted Plan requests a mutating structured file operation on it.  The
        authorization decision itself is not re-implemented here: acceptance is
        the decision.  ``_source_operation_contract_issues`` requires a complete
        structured ``write_file`` operation for an existing-file whole-file
        mutation; an ungrounded or otherwise unauthorized write never reaches an
        accepted status and never reaches this function.

    ``existing_readonly``
        source-grounded ``SOURCE_STATUS_EXISTING`` with no requested mutation.
        Materialization admitted the file as readable context the accepted Plan
        has no authority to change.

    ``creation_authorized``
        source-grounded ``SOURCE_STATUS_NEW`` (which the materializer sets only
        when ``creation_authorized`` holds) **and** the accepted Plan actually
        requested the creation.  A path that is merely creation-eligible is not
        granted: the Plan must request, the validator must grant.

    ``deletion_authorized``
        P50-CORE-20-R1 (bounded revision of the Phase 33C "never constructed"
        rule): only for a path that the accepted Plan requests with a canonical
        ``delete_file``, that ``deletion_authorized_paths`` (the operator's
        explicit declaration, :func:`operator_deletion_declaration`) names
        exactly, and that is source-grounded ``SOURCE_STATUS_EXISTING`` with a
        whole-file hash (observed, or a complete record), the same fence as
        ``existing_mutable``.  Any other Plan deletion still fails closed.
        Deletion authority is never inferred from a later observation (a
        missing file, a Change Set ``deleted_files`` entry, Execution
        behaviour), and the grant authorizes only the isolated candidate:
        publication still needs candidate-bound consent.

    ``accepted_creation_paths`` and ``accepted_existing_mutation_paths`` are
    narrow facts returned by the existing Plan Validator contract.  They cover
    the two accepted shapes where the validator deliberately permits a
    write-side operation without a source-materialization record.  Creation is
    still safe to represent because its grant carries no baseline hash.  An
    existing-file write is deliberately rejected here when its source evidence
    is absent: manufacturing an existing-file baseline digest would either be
    a whole-file mutation fence or fabricated evidence.

    ``existing_source_hashes`` (P47-CORE-24) maps an existing path to the
    Engine-observed SHA-256 of the whole file, observed under the source
    version its record captured.  An ``existing_mutable`` baseline must name
    the whole file publication later compares; a truncated record's
    ``content_hash`` names only its span.  It grants nothing: without a grant
    decision above it is ignored, and a mutable path with neither an observed
    hash nor a complete record fails closed.
    """

    scope_paths = {str(path) for path in (task_explicit_scope_paths or ()) if str(path)}
    creation_requests = {
        str(path) for path in (creation_requested_paths or ()) if str(path)
    }
    mutation_paths = plan_mutation_paths(plan)
    deletion_paths = plan_deletion_paths(plan)
    operator_deletions = {
        strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
        for path in (deletion_authorized_paths or ())
        if str(path).strip()
    }
    undeclared_deletions = deletion_paths - operator_deletions
    if undeclared_deletions:
        raise PathGrantError(
            "deletion_authorization_unavailable",
            "delete_file is not covered by the operator's deletion declaration: "
            + ", ".join(sorted(undeclared_deletions)[:8]),
        )
    conflicting_deletions = deletion_paths & mutation_paths
    if conflicting_deletions:
        raise PathGrantError(
            "deletion_target_also_mutated",
            "a Plan cannot both delete and write the same path: "
            + ", ".join(sorted(conflicting_deletions)[:8]),
        )
    mkdir_paths = {
        _normalized_plan_path(operation.get("path"))
        for step in plan or []
        if isinstance(step, Mapping)
        for operation in step.get("ops") or []
        if isinstance(operation, Mapping)
        and str(operation.get("op") or "").strip() == "mkdir"
        and _normalized_plan_path(operation.get("path"))
    }

    grants: list[PathGrant] = []
    undeclarable: list[str] = []
    incomplete_mutable: set[str] = set()
    source_paths: set[str] = set()
    for item in getattr(source_materialization, "files", ()) or ():
        relative_path = str(getattr(item, "relative_path", "") or "")
        if not relative_path:
            continue
        source_paths.add(relative_path)
        status = getattr(item, "status", None)
        baseline_content_hash: str | None
        if status == SOURCE_STATUS_EXISTING and relative_path in deletion_paths:
            baseline_content_hash = (existing_source_hashes or {}).get(
                relative_path
            ) or (
                getattr(item, "content_hash", None) if _complete_record(item) else None
            )
            if baseline_content_hash is None:
                continue  # reported below as missing deletion evidence
            grant_class = GrantClass.DELETION_AUTHORIZED
        elif status == SOURCE_STATUS_EXISTING:
            baseline_content_hash = getattr(item, "content_hash", None) or None
            if relative_path in mutation_paths:
                # An undeclarable target is denied by absence below; its
                # refusal is the declaration code, not missing evidence.
                try:
                    declare(relative_path)
                except PathDeclarationError as exc:
                    undeclarable.append(f"{relative_path}:{exc.code}")
                    continue
                baseline_content_hash = (existing_source_hashes or {}).get(
                    relative_path
                ) or (baseline_content_hash if _complete_record(item) else None)
                if baseline_content_hash is None:
                    incomplete_mutable.add(relative_path)
            if baseline_content_hash is None:
                # No durable source-grounding hash means no provable baseline,
                # and both existing classes require one.  No grant, no
                # authority.
                continue
            grant_class = (
                GrantClass.EXISTING_MUTABLE
                if relative_path in mutation_paths
                else GrantClass.EXISTING_READONLY
            )
        elif (
            status == SOURCE_STATUS_NEW
            and bool(getattr(item, "creation_authorized", False))
            and relative_path in creation_requests
        ):
            baseline_content_hash = None
            grant_class = GrantClass.CREATION_AUTHORIZED
        else:
            continue

        try:
            path = declare(relative_path)
        except PathDeclarationError as exc:
            undeclarable.append(f"{relative_path}:{exc.code}")
            continue

        grants.append(
            PathGrant(
                path=path,
                grant_class=grant_class,
                provenance=_provenance_for(relative_path, grant_class, scope_paths),
                baseline_content_hash=baseline_content_hash,
            )
        )

    missing_deletion_evidence = deletion_paths - {
        grant.path.value
        for grant in grants
        if grant.grant_class is GrantClass.DELETION_AUTHORIZED
    }
    if missing_deletion_evidence:
        raise PathGrantError(
            "deletion_source_evidence_missing",
            "delete_file target lacks existing-file source grounding with a "
            "whole-file hash: " + ", ".join(sorted(missing_deletion_evidence)[:8]),
        )
    existing_mutable_paths = {
        grant.path.value
        for grant in grants
        if grant.grant_class is GrantClass.EXISTING_MUTABLE
    }
    missing_existing_evidence = {
        strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
        for path in (accepted_existing_mutation_paths or ())
        if str(path).strip()
        and strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
        not in existing_mutable_paths
    }
    missing_existing_evidence.update(
        str(getattr(item, "relative_path", "") or "")
        for item in getattr(source_materialization, "files", ()) or ()
        if getattr(item, "status", None) == SOURCE_STATUS_EXISTING
        and str(getattr(item, "relative_path", "") or "") in mutation_paths
        and not getattr(item, "content_hash", None)
    )
    missing_existing_evidence.update(incomplete_mutable)
    missing_existing_evidence = {path for path in missing_existing_evidence if path}
    if missing_existing_evidence:
        raise PathGrantError(
            "existing_mutation_source_evidence_missing",
            "existing mutable write lacks source-grounding evidence: "
            + ", ".join(sorted(missing_existing_evidence)[:8]),
        )

    granted_paths = {grant.path.value for grant in grants}
    for raw_path in sorted(
        {
            strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
            for path in (accepted_creation_paths or ())
            if str(path).strip()
        }
    ):
        if raw_path in source_paths or raw_path in granted_paths:
            continue
        try:
            path = declare(raw_path)
        except PathDeclarationError as exc:
            undeclarable.append(f"{raw_path}:{exc.code}")
            continue
        grant = PathGrant(
            path=path,
            grant_class=GrantClass.CREATION_AUTHORIZED,
            provenance=_provenance_for(
                raw_path, GrantClass.CREATION_AUTHORIZED, scope_paths
            ),
            baseline_content_hash=None,
        )
        grants.append(grant)
        granted_paths.add(raw_path)

    authority = AcceptedPathAuthority.create(
        accepted_plan_identity=accepted_plan_identity(plan),
        workspace_identity=str(
            getattr(source_materialization, "workspace_identity", "") or ""
        ),
        maximum_scope_digest=maximum_scope_digest(
            task_explicit_scope_paths=scope_paths,
            source_materialization=source_materialization,
        ),
        grants=grants,
    )
    unauthorized_mkdir_paths = sorted(
        set(mkdir_paths) - set(authority.creation_parent_directories())
    )
    if unauthorized_mkdir_paths:
        raise PathGrantError(
            "mkdir_parent_authority_missing",
            "mkdir is not a deterministic parent materialization for a creation grant: "
            + ", ".join(unauthorized_mkdir_paths[:8]),
        )
    return authority, tuple(sorted(undeclarable))


def accepted_path_authority_from_verdict(verdict: Any) -> AcceptedPathAuthority | None:
    """Reconstruct a persisted authority from an accepted plan verdict.

    Accepts a verdict object, a serialized verdict mapping, or the ``details``
    mapping itself.  Returns ``None`` when no authority was recorded, and raises
    the ordinary :mod:`.path_authority` load errors for a malformed or tampered
    record — a forged record never loads as valid authority.

    This is a pure parser.  It performs no database access; the existing
    checkpoint persistence helper is its bounded Execution reader.
    """

    details = getattr(verdict, "details", None)
    if details is None and isinstance(verdict, Mapping):
        details = verdict.get("details", verdict)
    if not isinstance(details, Mapping):
        return None
    payload = details.get("accepted_path_authority")
    if payload is None:
        return None
    return AcceptedPathAuthority.from_dict(payload)
