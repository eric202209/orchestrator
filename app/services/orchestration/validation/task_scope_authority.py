"""Path authority of an attempt that has no Plan.

An accepted Plan is one answer to "who authorized this path?". Here the answer
is the operator's Task and the original project, fixed before anything changes
the attempt's workspace. The record names the attempt it belongs to and claims
no Plan. A captured change is never an input.

Only existing Python source of the project's own packages may change, and a
file may be deleted only when the Task declares it. Everything else has no
grant, which is denial: tests, configuration, documentation and new files.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Mapping

from .accepted_path_authority import _canonical_json, operator_deletion_declaration
from .integrity import is_python_test_path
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
    declare,
    observe,
)

SCHEMA_VERSION = "task-scope-authority/1"
CHECKPOINT_TYPE = "task_scope_authority"
_TEST_FOLDERS = frozenset({"tests", "test", "testing"})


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

    # Consumers shared with Plan authority read this; there is no Plan to name.
    accepted_plan_identity: ClassVar[None] = None

    def _content(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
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

    def grant_for(self, path: CanonicalPath) -> PathGrant | None:
        """The exact grant for ``path``; there is no folder or pattern grant."""

        return next((g for g in self.grants if g.path.value == path.value), None)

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


def _is_package_source(path: str, files: Mapping[str, str]) -> bool:
    parts = Path(path).parts
    return (
        path.endswith(".py")
        and len(parts) > 1
        and (parts[0] == "src" or f"{parts[0]}/__init__.py" in files)
        and not is_python_test_path(path)
        and parts[-1] != "conftest.py"
        and not _TEST_FOLDERS.intersection(parts)
    )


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
    grants = []
    for path, content in files.items():
        if content.startswith("not_grantable:"):
            continue
        if path in deletable:
            grant_class = GrantClass.DELETION_AUTHORIZED
        elif _is_package_source(path, files):
            grant_class = GrantClass.EXISTING_MUTABLE
        else:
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
    return TaskScopeAuthority(
        project_id=project_id,
        task_id=task_id,
        session_id=session_id,
        task_execution_id=task_execution_id,
        workspace_identity=str(workspace),
        task_text_sha256=hashlib.sha256(description.encode("utf-8")).hexdigest(),
        baseline_sha256=hashlib.sha256(_canonical_json(files)).hexdigest(),
        grants=AcceptedPathAuthority._canonical_grants(grants),
    )
