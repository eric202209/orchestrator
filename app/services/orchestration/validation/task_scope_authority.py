"""Path authority of an attempt that has no Plan.

An accepted Plan is one answer to "who authorized this path?". Here the answer
is the operator's Task and the original project, fixed before anything changes
the attempt's workspace. The record names the attempt it belongs to and claims
no Plan. A captured change is never an input.

Every regular file of the project may be edited: source, tests, data,
configuration and documentation. Two kinds are withheld, by name, because a
change of them reaches beyond the project's content: files that may hold
credentials, and hidden files and folders (``.github``, ``.pre-commit-config.yaml``), which
steer other tools. The Task grants a hidden one by naming its path.

A file may be deleted only when the Task declares it. New files cannot be named
in advance, so the scope holds a rule for them instead: any path that no file of
the original project occupies, except those two kinds. The rule and the list of
original files are part of the record, so a later change cannot widen them.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar

from .accepted_path_authority import _canonical_json, operator_deletion_declaration
from .path_authority import (
    AcceptedPathAuthority,
    CanonicalPath,
    EntryType,
    GrantClass,
    GrantProvenance,
    PathAuthorityError,
    PathGrant,
    PathGrantError,
    TrustClass,
    _grant_from_payload,
    classify_trust,
    declare,
    folded_parents,
    observe,
)

# Records of version 1 grant existing package source only and have no rule for
# new files. They still load, for the candidates that were made under them.
SCHEMA_VERSION = "task-scope-authority/2"
SCHEMA_VERSION_1 = "task-scope-authority/1"
CHECKPOINT_TYPE = "task_scope_authority"
_NAMED_HIDDEN_PATH = re.compile(
    r"(?<![\w./-])(?:[\w-][\w.-]*/)*\.[\w-][\w./-]*[\w-](?![\w/-])"
)


@dataclass(frozen=True)
class TaskScopeAuthority:
    """The frozen grants of exactly one attempt without a Plan."""

    project_id: int
    task_id: int
    session_id: int
    task_execution_id: int
    workspace_identity: str
    task_text_sha256: str
    baseline_sha256: str
    grants: tuple[PathGrant, ...]
    # The original project's files without a grant; None in version 1.
    withheld: tuple[str, ...] | None = None

    # Consumers shared with Plan authority read this; there is no Plan to name.
    accepted_plan_identity: ClassVar[None] = None

    def _content(self) -> dict[str, Any]:
        rule = (
            {"schema_version": SCHEMA_VERSION_1}
            if self.withheld is None
            else {"schema_version": SCHEMA_VERSION, "withheld": list(self.withheld)}
        )
        return {
            **rule,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "task_execution_id": self.task_execution_id,
            "workspace_identity": self.workspace_identity,
            "task_text_sha256": self.task_text_sha256,
            "baseline_sha256": self.baseline_sha256,
            "grants": [grant.payload() for grant in self.grants],
        }

    @property
    def authority_identity(self) -> str:
        return hashlib.sha256(_canonical_json(self._content())).hexdigest()

    @cached_property
    def _granted(self) -> dict[str, PathGrant]:
        return {grant.path.value: grant for grant in self.grants}

    @cached_property
    def _occupied(self) -> tuple[frozenset[str], frozenset[str]]:
        """The original project's files and folders, without regard to case."""

        files, folders = set(), set()
        for path in (*(g.path for g in self.grants), *map(_plain, self.withheld or ())):
            files.add(path.fold_key)
            folders.update(folded_parents(path))
        return frozenset(files), frozenset(folders)

    def may_create(self, path: CanonicalPath) -> bool:
        """Whether ``path`` is a file the attempt may add; never an original one."""

        exact = self._granted.get(path.value)
        if exact is not None or self.withheld is None:
            return bool(exact and exact.grant_class is GrantClass.CREATION_AUTHORIZED)
        files, folders = self._occupied
        return not (
            path.fold_key in files
            or path.fold_key in folders
            or files.intersection(folded_parents(path))
            or classify_trust(path) is not TrustClass.PRODUCT
            or _is_withheld(path.value)
        )

    def grant_for(self, path: CanonicalPath) -> PathGrant | None:
        """The recorded grant for ``path``, or the rule's grant for a new file."""

        grant = self._granted.get(path.value)
        if grant is None and self.may_create(path):
            grant = PathGrant(
                path=path,
                grant_class=GrantClass.CREATION_AUTHORIZED,
                provenance=GrantProvenance.TASK_EXPLICIT_SCOPE,
            )
        return grant

    def to_dict(self) -> dict[str, Any]:
        return {**self._content(), "authority_identity": self.authority_identity}

    @classmethod
    def from_dict(cls, payload: Any) -> "TaskScopeAuthority":
        """Parse a stored record; one that was altered never loads."""

        try:
            authority = cls(
                **{
                    name: int(payload[name])
                    for name in (
                        "project_id",
                        "task_id",
                        "session_id",
                        "task_execution_id",
                    )
                },
                **{
                    name: str(payload[name])
                    for name in (
                        "workspace_identity",
                        "task_text_sha256",
                        "baseline_sha256",
                    )
                },
                grants=AcceptedPathAuthority._canonical_grants(
                    _grant_from_payload(item) for item in payload["grants"]
                ),
                withheld=(
                    None
                    if payload["schema_version"] == SCHEMA_VERSION_1
                    else tuple(str(path) for path in payload["withheld"])
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PathGrantError(
                "authority_payload_invalid", f"malformed Task scope record: {exc!r}"
            ) from exc
        if authority.to_dict() != payload:
            raise PathGrantError(
                "authority_identity_mismatch",
                "stored Task scope record does not match its identity",
            )
        return authority


def _project_files(root: Path) -> dict[str, str]:
    """Every tracked path with its content hash, or what it is instead."""

    from app.services.workspace.workspace_paths import is_hydration_excluded_path

    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if is_hydration_excluded_path(relative) or (
            path.is_dir() and not path.is_symlink()
        ):
            continue
        try:
            seen = observe(root, declare(relative.as_posix()))
            regular = seen.entry_type is EntryType.REGULAR_FILE
            product = seen.trust_class is TrustClass.PRODUCT
            found[relative.as_posix()] = (
                seen.content_sha256
                if regular and product and seen.content_sha256
                else f"not_grantable:{seen.entry_type.value}:{seen.byte_length}"
            )
        except PathAuthorityError as exc:
            found[relative.as_posix()] = f"not_grantable:{exc.code}"
    return found


def _plain(path: str) -> CanonicalPath:
    """A path as it is on disk, also one that no grant could name."""

    return CanonicalPath(path, tuple(path.split("/")))


def _credentials(path: str) -> bool:
    from app.services.orchestration.execution.sandbox_gateway import (
        _credential_like,
        _environment_template,
    )

    name = path.rpartition("/")[2]
    return _credential_like(name) and not _environment_template(name)


def _is_withheld(path: str) -> bool:
    return _credentials(path) or any(part.startswith(".") for part in path.split("/"))


def _named_hidden_files(description: str) -> set[str]:
    """Hidden paths the Task names, for example ``.github/workflows/test.yml``."""

    named = set()
    for text in _NAMED_HIDDEN_PATH.findall(description):
        try:
            path = declare(text)
        except PathAuthorityError:
            continue
        if classify_trust(path) is TrustClass.PRODUCT and not _credentials(path.value):
            named.add(path.value)
    return named


def build_task_scope_authority(
    *,
    project_id: int,
    task_id: int,
    session_id: int,
    task_execution_id: int,
    description: str,
    project_root: Path,
    workspace: Path,
) -> TaskScopeAuthority:
    """Grants from the Task and the original project, before any change."""

    project_root, workspace = project_root.resolve(), workspace.resolve()
    if workspace == project_root:
        raise PathGrantError(
            "task_scope_workspace_not_isolated",
            "a Task scope needs a workspace apart from the project",
        )
    files = _project_files(project_root)
    if _project_files(workspace) != files:
        raise PathGrantError(
            "task_scope_workspace_already_changed",
            "the workspace differs from the project before its scope was recorded",
        )
    deletable = operator_deletion_declaration(description).authorized
    named = _named_hidden_files(description)
    grants, withheld = [], []
    for path, content in files.items():
        if content.startswith("not_grantable:"):
            withheld.append(path)
            continue
        if path in deletable:
            grant_class = GrantClass.DELETION_AUTHORIZED
        elif path in named or not _is_withheld(path):
            grant_class = GrantClass.EXISTING_MUTABLE
        else:
            withheld.append(path)
            continue
        grants.append(
            PathGrant(
                path=declare(path),
                grant_class=grant_class,
                provenance=(
                    GrantProvenance.TASK_EXPLICIT_SCOPE
                    if path in deletable
                    else GrantProvenance.SOURCE_GROUNDING
                ),
                baseline_content_hash=content,
            )
        )
    # A new hidden file has to be named; the rule for new files leaves it out.
    # Longest first, so that naming a folder beside its file grants the file.
    present = {_plain(path).fold_key for path in files}
    taken = present.union(*(folded_parents(_plain(path)) for path in files))
    for path in map(declare, sorted(named, key=len, reverse=True)):
        above = folded_parents(path)
        if path.fold_key in taken or present.intersection(above):
            continue
        taken.update((path.fold_key, *above))
        grants.append(
            PathGrant(
                path=path,
                grant_class=GrantClass.CREATION_AUTHORIZED,
                provenance=GrantProvenance.TASK_EXPLICIT_SCOPE,
            )
        )
    return TaskScopeAuthority(
        project_id=project_id,
        task_id=task_id,
        session_id=session_id,
        task_execution_id=task_execution_id,
        workspace_identity=str(workspace),
        task_text_sha256=hashlib.sha256(description.encode("utf-8")).hexdigest(),
        baseline_sha256=hashlib.sha256(_canonical_json(files)).hexdigest(),
        grants=AcceptedPathAuthority._canonical_grants(grants),
        withheld=tuple(withheld),
    )
