"""Canonical baseline, archive, and cleanup ownership service."""

from __future__ import annotations

import ast
import logging
import difflib
import hashlib
import io
import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import (
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
    User,
)
from app.services.auth.authorization import destructive_publication_authority_basis
from app.services.orchestration.lifecycle.transitions import (
    autonomous_continuation_owns_generation,
)
from app.services.orchestration.review_policy.change_sets import (
    known_failure_refusal,
)
from app.services.orchestration.state.persistence import (
    load_accepted_path_authority,
    load_task_scope_authority,
)
from app.services.orchestration.validation.candidate_checks import (
    candidate_delta_identity,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    PathAuthorityError,
    declare,
    publication_scope_violations,
)
from app.services.orchestration.validation.task_scope_authority import (
    TaskScopeAuthority,
)
from app.services.workspace.canonical_mutation_service import CanonicalMutationService
from app.services.workspace.project_mutation_lock import (
    clear_publication_attempt,
    write_publication_attempt,
)
from app.services.workspace.workspace_paths import (
    HYDRATION_EXCLUDED_NAMES,
    LEGACY_BASELINE_DIR_NAME,
    ORIGINALS_DIR_NAME,
    PROJECT_GITIGNORE_GUARD_END,
    PROJECT_GITIGNORE_GUARD_LINES,
    PROJECT_GITIGNORE_GUARD_START,
    PROMOTED_WORKSPACE_ARCHIVE_ROOT,
    REQUESTED_CHANGES_ARCHIVE_ROOT,
    RETAINED_WORKSPACE_ARCHIVE_ROOT,
    TASK_REPORT_RE,
    is_executor_runtime_scaffold,
    is_hydration_excluded_path,
    WorkspaceCopyRefused,
    copy_regular_file,
    resolve_project_root,
)

logger = logging.getLogger(__name__)


def _destination_state(path: Path) -> tuple[str, str | None]:
    """Absent, or a regular file's whole-content SHA-256; anything else is opaque."""

    if not os.path.lexists(path):
        return ("absent", None)
    if path.is_symlink() or not path.is_file():
        return ("other", None)
    try:
        return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    except OSError:
        return ("unreadable", None)


_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@$")


def _functions(lines: list[str]) -> dict[str, list[tuple[int, int]]]:
    """First and last line of each function and method, with its decorators."""

    found: dict[str, list[tuple[int, int]]] = {}

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                last = child.end_lineno or first
                found.setdefault(owner + child.name, []).append((first, last))
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{owner}{child.name}.")
            elif isinstance(child, (ast.stmt, ast.excepthandler)):
                visit(child, owner)

    # Python counts only these line ends.
    if any(not line.endswith("\n") for line in lines[:-1]):
        raise ValueError("line numbers would differ")
    visit(ast.parse("".join(lines)), "")
    return found


def _text_lines(text: str) -> list[str]:
    """The lines as Git and editors count them; splitlines() also ends one at a form feed."""

    return list(io.StringIO(text, newline="\n"))


def _name_changed_functions(
    diff_lines: Iterable[str], before: list[str], after: list[str]
) -> Iterator[str]:
    """Name in each hunk header the existing functions whose code it changes.

    A hunk shows three lines around a change, which often do not include the
    ``def`` line. Presentation only: it does not say that a change is unintended.
    """

    try:
        old, new = _functions(before), _functions(after)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        old, new = {}, {}

    def text(lines: list[str], spans: list[tuple[int, int]]) -> list[str]:
        return ["".join(lines[first - 1 : last]) for first, last in spans]

    changed = [
        name
        for name, spans in old.items()
        if text(before, spans) != text(after, new.get(name, []))
    ]

    def heading(hunk: list[str]) -> str:
        """The header of a hunk with the names of what its lines change."""

        header = _HUNK_HEADER.match(hunk[0])
        if header is None:
            return hunk[0]
        start, count, new_start, _ = (int(v) if v else 1 for v in header.groups())
        at, new_at = start - 1 if count else start, new_start - 1
        touched = set()
        for line in hunk[1:]:
            at += line[0] != "+"
            new_at += line[0] != "-"
            for name in changed:
                if line[0] == "-":
                    hit = any(first <= at <= last for first, last in old[name])
                elif line[0] == "+":
                    # Also new code between two lines of the old function.
                    hit = any(first <= at < last for first, last in old[name]) or any(
                        first <= new_at <= last for first, last in new.get(name, [])
                    )
                else:
                    continue
                if hit:
                    touched.add(name)
        names = ", ".join(name for name in changed if name in touched)
        return f"{hunk[0].rstrip()} {names}\n" if names else hunk[0]

    hunk: list[str] = []
    for line in [*diff_lines, None]:
        if line is None or line.startswith("@@"):
            if hunk:
                yield heading(hunk)
                yield from hunk[1:]
            hunk = []
        if line is not None and (hunk or line.startswith("@@")):
            hunk.append(line)
        elif line is not None:
            yield line


class BaselinePromotionService:
    """Own canonical baseline mutations and workspace archive operations."""

    def __init__(
        self,
        db: Session,
        *,
        canonical_mutations: CanonicalMutationService | None = None,
    ):
        self.db = db
        self.canonical_mutations = canonical_mutations or CanonicalMutationService()

    def get_project_root(self, project: Project) -> Path:
        return resolve_project_root(project, self.db)

    @staticmethod
    def _file_digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def get_project_tasks(self, project_id: int) -> list[Task]:
        return (
            self.db.query(Task)
            .filter(Task.project_id == project_id)
            .order_by(
                Task.plan_position.asc().nullslast(),
                Task.priority.desc(),
                Task.created_at.asc().nullslast(),
                Task.id.asc(),
            )
            .all()
        )

    def get_project_baseline_dir(self, project: Project) -> Path:
        return self.get_project_root(project)

    def get_legacy_project_baseline_dir(self, project: Project) -> Path:
        return self.get_project_root(project) / LEGACY_BASELINE_DIR_NAME

    def get_existing_project_baseline_dirs(self, project: Project) -> list[Path]:
        baseline_dirs: list[Path] = []
        canonical_dir = self.get_project_baseline_dir(project)
        legacy_dir = self.get_legacy_project_baseline_dir(project)
        for candidate in (canonical_dir, legacy_dir):
            if candidate.exists() and candidate not in baseline_dirs:
                baseline_dirs.append(candidate)
        return baseline_dirs

    def ensure_project_gitignore_guard(self, project: Project) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        project_root.mkdir(parents=True, exist_ok=True)
        gitignore_path = project_root / ".gitignore"
        existing = (
            gitignore_path.read_text(encoding="utf-8")
            if gitignore_path.exists()
            else ""
        )
        pattern = re.compile(
            rf"{re.escape(PROJECT_GITIGNORE_GUARD_START)}.*?{re.escape(PROJECT_GITIGNORE_GUARD_END)}",
            re.DOTALL,
        )
        guard_block = self._gitignore_guard_block(PROJECT_GITIGNORE_GUARD_LINES)
        if pattern.search(existing):
            if self._gitignore_already_covers_guard_entries(existing):
                updated = existing
            else:
                updated = pattern.sub(guard_block, existing)
        elif self._gitignore_already_covers_guard_entries(existing):
            return {
                "changed": False,
                "path": str(gitignore_path),
                "entries": PROJECT_GITIGNORE_GUARD_LINES,
                "reason": "entries_already_present",
            }
        else:
            missing_entries = self._missing_gitignore_guard_entries(existing)
            guard_block = self._gitignore_guard_block(missing_entries)
            normalized_existing = existing.rstrip()
            updated = (
                f"{normalized_existing}\n\n{guard_block}\n"
                if normalized_existing
                else f"{guard_block}\n"
            )

        if updated == existing:
            return {
                "changed": False,
                "path": str(gitignore_path),
                "entries": PROJECT_GITIGNORE_GUARD_LINES,
            }

        gitignore_path.write_text(updated, encoding="utf-8")
        gitignore_path.chmod(0o666)
        return {
            "changed": True,
            "path": str(gitignore_path),
            "entries": PROJECT_GITIGNORE_GUARD_LINES,
        }

    @staticmethod
    def _gitignore_guard_block(entries: list[str]) -> str:
        return "\n".join(
            [
                PROJECT_GITIGNORE_GUARD_START,
                *entries,
                PROJECT_GITIGNORE_GUARD_END,
            ]
        )

    @staticmethod
    def _gitignore_already_covers_guard_entries(existing: str) -> bool:
        existing_rules = BaselinePromotionService._gitignore_rules(existing)
        return all(entry in existing_rules for entry in PROJECT_GITIGNORE_GUARD_LINES)

    @staticmethod
    def _missing_gitignore_guard_entries(existing: str) -> list[str]:
        existing_rules = BaselinePromotionService._gitignore_rules(existing)
        return [
            entry
            for entry in PROJECT_GITIGNORE_GUARD_LINES
            if entry not in existing_rules
        ]

    @staticmethod
    def _gitignore_rules(existing: str) -> set[str]:
        existing_rules = {
            line.strip()
            for line in existing.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        return existing_rules

    def _iter_copy_candidates(
        self, project: Project, source_dir: Path
    ) -> list[tuple[Path, Path]]:
        project_root = self.get_project_root(project).resolve()
        task_subfolders = {
            task.task_subfolder
            for task in self.get_project_tasks(project.id)
            if getattr(task, "task_subfolder", None)
        }
        candidates: list[tuple[Path, Path]] = []
        for source_path in source_dir.rglob("*"):
            is_symlink = source_path.is_symlink()
            if source_path.is_dir() and not is_symlink:
                continue
            relative = source_path.relative_to(source_dir)
            if source_dir.resolve() == project_root and relative.parts:
                first_part = relative.parts[0]
                if (
                    first_part in task_subfolders
                    or first_part in HYDRATION_EXCLUDED_NAMES
                    or first_part == LEGACY_BASELINE_DIR_NAME
                ):
                    continue
            if is_hydration_excluded_path(relative):
                continue
            if TASK_REPORT_RE.match(source_path.name):
                continue
            if is_symlink:
                raise PathAuthorityError(
                    "publication_source_unsafe",
                    f"unsafe source contains a symlink: {relative.as_posix()}",
                )
            candidates.append((relative, source_path))
        return candidates

    def _copy_tree_into_target(
        self,
        project: Project,
        source_dir: Path,
        target_dir: Path,
        overwrite: bool,
    ) -> int:
        candidates = self._iter_copy_candidates(project, source_dir)
        for relative, _source_path in candidates:
            if not self._destination_is_containable(target_dir, relative):
                raise PathAuthorityError(
                    "publication_destination_symlink",
                    f"unsafe destination contains a symlink: {relative.as_posix()}",
                )

        copied = 0
        for relative, source_path in candidates:
            destination = target_dir / relative
            if destination.exists() and not overwrite:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._copy_publication_file(source_dir, relative, destination)
            copied += 1
        return copied

    @staticmethod
    def _copy_publication_file(
        source_dir: Path, relative: Path, destination: Path
    ) -> None:
        try:
            copy_regular_file(source_dir, relative, destination)
        except WorkspaceCopyRefused as exc:
            raise PathAuthorityError("publication_source_unsafe", str(exc)) from exc

    def _change_set_artifact_files_root(
        self, project: Project, task_execution_id: int
    ) -> Path:
        """Relocated change-set artifact files if present, else the historical ones.

        Publication reads the same directory the change-set service wrote; the
        lookup is delegated so exactly one module owns where that is.
        """
        from app.services.workspace.changeset_service import change_set_dir_for_read

        return (
            change_set_dir_for_read(
                self.get_project_root(project),
                getattr(project, "id", None),
                task_execution_id,
                db=self.db,
            )
            / "files"
        )

    @staticmethod
    def _safe_change_set_relative_path(relative_path: str) -> Optional[Path]:
        path = Path(relative_path)
        if (
            not relative_path
            or path.is_absolute()
            or ".." in path.parts
            or is_hydration_excluded_path(path)
            or TASK_REPORT_RE.match(path.name)
        ):
            return None
        return path

    @staticmethod
    def _destination_is_containable(baseline_dir: Path, relative: Path) -> bool:
        """Reject a baseline write destination reachable only through a symlink.

        Phase 33C-1: `_safe_change_set_relative_path` is a *lexical* declaration
        check and provably cannot see a symlink, so a `some/link -> /etc` segment
        already present in the canonical baseline would make `shutil.copy2` write
        through it and mutate a target outside the baseline.  Each segment is
        observed with `lstat` semantics (`Path.is_symlink`), never resolved, so
        the check is symmetric with the trusted-inventory rule: a symlink is
        observed as a symlink, and an untrusted write through one fails closed.
        """

        current = baseline_dir
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return False
        return True

    def _preflight_target_baselines(
        self,
        *,
        baseline_dir: Path,
        change_set: dict[str, Any],
        publication_authority: dict[str, Any] | None,
    ) -> None:
        """Refuse publication when a target drifted from its accepted baseline.

        The accepted Path Authority already carries the source-grounding
        content hash for existing files.  Reuse that evidence at the canonical
        publication boundary instead of introducing another baseline identity.
        This is a complete preflight: no copy or deletion is attempted until
        every declared destination is compatible.
        """

        if publication_authority is None:
            # The db-free service seam is retained for historical copy-mechanics
            # tests. Production publication always resolves an authority above.
            return
        authority = publication_authority.get("_authority")
        if authority is None:
            raise PathAuthorityError(
                "publication_baseline_evidence_missing",
                "publication has no accepted Path Authority baseline evidence",
            )

        operations = (
            (
                "added",
                GrantClass.CREATION_AUTHORIZED,
                change_set.get("added_files") or [],
            ),
            (
                "modified",
                GrantClass.EXISTING_MUTABLE,
                change_set.get("modified_files") or [],
            ),
            (
                "deleted",
                GrantClass.DELETION_AUTHORIZED,
                change_set.get("deleted_files") or [],
            ),
        )
        for operation, required_class, raw_paths in operations:
            for raw_path in raw_paths:
                relative = self._safe_change_set_relative_path(str(raw_path))
                if relative is None:
                    continue
                declared = declare(relative.as_posix())
                grant = authority.grant_for(declared)
                if grant is None or grant.grant_class is not required_class:
                    # The scope preflight owns the ordinary authorization
                    # refusal. Keep this guard fail-closed if that contract is
                    # ever changed independently.
                    raise PathAuthorityError(
                        "publication_baseline_evidence_missing",
                        f"no applicable baseline grant for {operation}:{relative.as_posix()}",
                    )

                destination = baseline_dir / relative
                if operation == "added":
                    if destination.exists() or destination.is_symlink():
                        raise PathAuthorityError(
                            "publication_baseline_conflict",
                            json.dumps(
                                {
                                    "operation": operation,
                                    "path": relative.as_posix(),
                                    "reason": "unexpected_existing_target",
                                },
                                sort_keys=True,
                            ),
                        )
                    continue

                expected_hash = grant.baseline_content_hash
                if not expected_hash:
                    raise PathAuthorityError(
                        "publication_baseline_evidence_missing",
                        f"{operation}:{relative.as_posix()} has no baseline content hash",
                    )
                if not destination.is_file():
                    actual = "missing" if not destination.exists() else "non_file"
                    raise PathAuthorityError(
                        "publication_baseline_conflict",
                        json.dumps(
                            {
                                "operation": operation,
                                "path": relative.as_posix(),
                                "reason": "target_state_changed",
                                "expected": expected_hash,
                                "actual": actual,
                            },
                            sort_keys=True,
                        ),
                    )
                actual_hash = self._file_digest(destination)
                if actual_hash != expected_hash:
                    raise PathAuthorityError(
                        "publication_baseline_conflict",
                        json.dumps(
                            {
                                "operation": operation,
                                "path": relative.as_posix(),
                                "reason": "target_content_changed",
                                "expected": expected_hash,
                                "actual": actual_hash,
                            },
                            sort_keys=True,
                        ),
                    )

    def _load_publication_authority(
        self,
        *,
        project: Project,
        task: Task,
        change_set: dict[str, Any],
        source_dir: Path,
        require_candidate_identity: bool = True,
    ) -> dict[str, Any] | None:
        """Bind a Change Set to the persisted APA before any baseline write.

        Publication consumes the generic task/session/TaskExecution/Plan-fenced
        loader.  It does not compare the physical staging path to
        ``workspace_identity``: the Change Set artifact is the existing durable
        snapshot-transfer boundary, and candidate identity plus the exact
        execution lineage are the continuity proof after Runtime Workspace
        disposal.  P46C-01-C5: the workspace the Change Set was captured from
        (its recorded ``target_path``, not the staging path) selects this
        attempt's authority when another attempt accepted the same Plan.

        ``db is None`` is retained only for provider-free lower-level service
        tests that exercise copy mechanics without an orchestration graph.  All
        production TaskService instances have a database session and fail closed
        when the authority or validation lineage is absent.
        """

        if self.db is None:
            return None
        task_execution_id = change_set.get("task_execution_id")
        try:
            task_execution_id = int(task_execution_id)
        except (TypeError, ValueError) as exc:
            raise PathAuthorityError(
                "publication_execution_identity_missing",
                "publication Change Set has no valid task_execution_id",
            ) from exc
        execution = (
            self.db.query(TaskExecution)
            .filter(TaskExecution.id == task_execution_id)
            .one_or_none()
        )
        if execution is None:
            raise PathAuthorityError(
                "publication_execution_missing",
                f"TaskExecution {task_execution_id} does not exist",
            )
        if execution.task_id != task.id:
            raise PathAuthorityError(
                "publication_task_identity_mismatch",
                f"TaskExecution {task_execution_id} belongs to task {execution.task_id}",
            )
        if change_set.get("task_id") not in {None, task.id}:
            raise PathAuthorityError(
                "publication_change_set_task_mismatch",
                f"Change Set belongs to task {change_set.get('task_id')}",
            )
        if change_set.get("project_id") not in {None, project.id}:
            raise PathAuthorityError(
                "publication_change_set_project_mismatch",
                f"Change Set belongs to project {change_set.get('project_id')}",
            )
        session_id = change_set.get("session_id")
        if session_id is None:
            session_id = execution.session_id
        if int(session_id) != int(execution.session_id):
            raise PathAuthorityError(
                "publication_session_identity_mismatch",
                f"Change Set session {session_id} does not match execution session {execution.session_id}",
            )
        raw_plan = getattr(task, "steps", None)
        try:
            plan = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
        except (TypeError, ValueError) as exc:
            raise PathAuthorityError(
                "publication_plan_invalid",
                "Task plan cannot be decoded for publication binding",
            ) from exc
        captured_workspace = change_set.get("target_path")
        workspace_identity = (
            str(Path(str(captured_workspace)).resolve()) if captured_workspace else None
        )
        # An attempt that ran without a Plan has the scope recorded for it, also
        # when the Task holds a Plan that this attempt did not use.
        authority: Any = load_task_scope_authority(
            self.db, task_execution=execution, workspace_identity=workspace_identity
        )
        if authority is None:
            if not isinstance(plan, list):
                raise PathAuthorityError(
                    "publication_plan_missing",
                    "Task has no accepted executable Plan for publication binding",
                )
            authority = load_accepted_path_authority(
                self.db,
                task_id=task.id,
                session_id=int(execution.session_id),
                task_execution_id=task_execution_id,
                plan=plan,
                workspace_identity=workspace_identity,
            )
        violations = publication_scope_violations(
            authority,
            added_paths=change_set.get("added_files") or [],
            modified_paths=change_set.get("modified_files") or [],
            deleted_paths=change_set.get("deleted_files") or [],
        )
        if violations:
            raise PathAuthorityError(
                "publication_scope_violation",
                json.dumps(
                    {
                        "authority_identity": authority.authority_identity,
                        "violations": list(violations)[:20],
                    },
                    sort_keys=True,
                ),
            )

        if not require_candidate_identity:
            return {
                "_authority": authority,
                "authority_identity": authority.authority_identity,
                "accepted_plan_identity": authority.accepted_plan_identity,
                "task_execution_id": task_execution_id,
                "session_id": int(execution.session_id),
            }

        candidate_identity = candidate_delta_identity(
            change_set, project_dir=source_dir
        )
        self._require_validated_candidate(execution, candidate_identity, authority)
        return {
            "_authority": authority,
            "authority_identity": authority.authority_identity,
            "accepted_plan_identity": authority.accepted_plan_identity,
            "candidate_delta_identity": candidate_identity,
            "task_execution_id": task_execution_id,
            "session_id": int(execution.session_id),
        }

    def _require_validated_candidate(
        self, execution: TaskExecution, candidate_identity: str, authority: Any
    ) -> None:
        """Refuse a candidate without a passing verdict on exactly its content."""

        verdict = self._latest_completion_verdict(execution, candidate_identity)
        if verdict is None or verdict.get("status") not in {"accepted", "warning"}:
            raise PathAuthorityError(
                "publication_candidate_identity_unvalidated",
                json.dumps(
                    {
                        "authority_identity": authority.authority_identity,
                        "candidate_delta_identity": candidate_identity,
                        "stage": "candidate_validation",
                    },
                    sort_keys=True,
                ),
            )
        self._require_no_known_failure(
            ((verdict or {}).get("details") or {}).get("validation_evidence")
        )

    def _latest_completion_verdict(
        self, execution: TaskExecution, candidate_identity: str
    ) -> Optional[dict[str, Any]]:
        """The last Completion verdict of this execution on this candidate.

        P51-CORE-55: the last one decides. An earlier acceptance of the same
        content does not outlive a later refusal of it.
        """

        checkpoints = (
            self.db.query(TaskCheckpoint)
            .filter(
                TaskCheckpoint.task_id == execution.task_id,
                TaskCheckpoint.session_id == int(execution.session_id),
                TaskCheckpoint.checkpoint_type == "validation_task_completion",
            )
            .order_by(TaskCheckpoint.id.desc())
        )
        for checkpoint in checkpoints:
            if (
                execution.created_at is not None
                and checkpoint.created_at is not None
                and checkpoint.created_at < execution.created_at
            ):
                continue
            try:
                verdict = json.loads(checkpoint.state_snapshot or "")
            except (TypeError, ValueError):
                continue
            if (
                not isinstance(verdict, dict)
                or verdict.get("candidate_identity") != candidate_identity
            ):
                continue
            # A cancelled attempt can still be finishing when the next one of the
            # same Session has begun; its verdicts name it.
            evidence = (verdict.get("details") or {}).get("task_acceptance_evidence")
            judged = verdict.get("task_execution_id") or (evidence or {}).get(
                "task_execution_id"
            )
            if judged == execution.id or (
                judged is None and self._only_possible_attempt(execution, checkpoint)
            ):
                return verdict
        return None

    def _only_possible_attempt(
        self, execution: TaskExecution, checkpoint: TaskCheckpoint
    ) -> bool:
        """Whether nobody else can have written an older verdict without a name.

        An attempt that began after the verdict cannot have.
        """

        others = self.db.query(TaskExecution.id).filter(
            TaskExecution.task_id == execution.task_id,
            TaskExecution.session_id == execution.session_id,
            TaskExecution.id != execution.id,
        )
        if checkpoint.created_at is not None:
            others = others.filter(
                or_(
                    TaskExecution.created_at.is_(None),
                    TaskExecution.created_at <= checkpoint.created_at,
                )
            )
        return others.first() is None

    def _load_task_workspace_publication_authority(
        self,
        *,
        project: Project,
        task: Task,
        source_dir: Path,
        target_dir: Path,
    ) -> dict[str, Any] | None:
        """Bind legacy whole-task publication to one unambiguous execution.

        Whole-task promotion predates the captured Change Set route.  Its durable
        continuity proof is the sole TaskExecution for the task, its accepted
        Plan, the APA and a passing Completion verdict on exactly the files it
        would write; multiple or missing executions fail closed rather than
        selecting an unfenced latest record.  Baseline rebuilds intentionally bypass this
        candidate gate because they reconstitute already-promoted workspaces.
        """

        if self.db is None:
            return None
        executions = (
            self.db.query(TaskExecution)
            .filter(TaskExecution.task_id == task.id)
            .order_by(TaskExecution.id.asc())
            .all()
        )
        if len(executions) != 1:
            raise PathAuthorityError(
                "publication_execution_ambiguous",
                f"whole-task publication requires exactly one TaskExecution; found {len(executions)}",
            )
        execution = executions[0]
        authority_metadata = self._load_publication_authority(
            project=project,
            task=task,
            change_set={
                "project_id": project.id,
                "task_id": task.id,
                "session_id": execution.session_id,
                "task_execution_id": execution.id,
                "added_files": [],
                "modified_files": [],
                "deleted_files": [],
            },
            source_dir=source_dir,
            require_candidate_identity=False,
        )
        authority = authority_metadata["_authority"]
        added: list[str] = []
        modified: list[str] = []
        changed: list[str] = []
        for relative, source_path in self._iter_copy_candidates(project, source_dir):
            if not self._destination_is_containable(target_dir, relative):
                raise PathAuthorityError(
                    "publication_destination_symlink",
                    f"unsafe destination contains a symlink: {relative.as_posix()}",
                )
            target = target_dir / relative
            if not target.exists():
                added.append(relative.as_posix())
                continue
            modified.append(relative.as_posix())
            if not target.is_file() or target.read_bytes() != source_path.read_bytes():
                changed.append(relative.as_posix())
        violations = publication_scope_violations(
            # The loader always returns a publication authority for production
            # calls; the conditional keeps the db-free unit seam typed.
            authority=authority,
            added_paths=added,
            modified_paths=modified,
        )
        if violations:
            raise PathAuthorityError(
                "publication_scope_violation",
                json.dumps(
                    {
                        "authority_identity": authority.authority_identity,
                        "violations": list(violations)[:20],
                    },
                    sort_keys=True,
                ),
            )
        if added or changed:
            self._require_validated_candidate(
                execution,
                candidate_delta_identity(
                    {"added_files": added, "modified_files": changed},
                    project_dir=source_dir,
                ),
                authority,
            )
        return authority_metadata

    @staticmethod
    def _require_no_known_failure(evidence: Any) -> None:
        """Refuse a candidate kept although it is known to fail tests.

        P51-CORE-55: it was kept to be inspected and corrected. The test or the
        change is wrong, and publishing would put both into the project. When the
        Task asks for what an original test forbids, the change has to include
        that test: then the reviewer decides on both together.
        """

        refusal = known_failure_refusal(evidence)
        if refusal:
            raise PathAuthorityError("publication_verification_unresolved", refusal)

    @staticmethod
    def _require_operator_approval(
        publication_authority: dict[str, Any] | None,
        approval: Optional[dict[str, Any]],
    ) -> None:
        """Refuse a candidate without a Plan that no operator approved.

        For Plan-backed candidates the callers decide this, by review policy. A
        candidate without a Plan has no such policy: only the review routes hold
        an approval, and it names one attempt and the content that was reviewed.
        """

        authority = (publication_authority or {}).get("_authority")
        if not isinstance(authority, TaskScopeAuthority):
            return
        if not (approval or {}).get("approved_by"):
            raise PathAuthorityError(
                "publication_approval_required",
                "a candidate without a Plan is published only by an operator's approval",
            )
        mismatched = [
            key
            for key in ("task_execution_id", "candidate_delta_identity")
            if approval.get(key) != publication_authority[key]
        ]
        if mismatched:
            raise PathAuthorityError(
                "publication_approval_mismatch",
                "the approval is for another attempt or content: "
                + ", ".join(mismatched),
            )

    @staticmethod
    def deletion_scope(change_set: dict[str, Any]) -> list[str]:
        """The complete, normalized deletion scope of one Change Set."""

        return sorted({str(path) for path in (change_set.get("deleted_files") or [])})

    def _require_deletion_consent(
        self,
        *,
        project: Project,
        task: Task,
        change_set: dict[str, Any],
        deleted_scope: list[str],
        publication_authority: dict[str, Any] | None,
        source_dir: Path,
        consent: Optional[dict[str, Any]],
    ) -> None:
        """Refuse a deleting Candidate without consent bound to exactly it.

        P50-CORE-19-R1: publication of deletions needs one operator decision
        naming this project, Task, TaskExecution, Change Set, the validated
        candidate delta identity (which covers every deleted path) and the
        complete deletion scope, made by an actor who currently holds
        destructive publication authority. The identity is recomputed here,
        under the publication lock, so a candidate changed after inspection
        no longer matches. Automatic callers hold no consent and are refused
        before any write; the whole Candidate stays intact.
        """

        task_execution_id = int(change_set["task_execution_id"])
        if consent is None:
            raise PathAuthorityError(
                "publication_deletion_consent_required",
                json.dumps(
                    {
                        "task_execution_id": task_execution_id,
                        "deleted_count": len(deleted_scope),
                    },
                    sort_keys=True,
                ),
            )
        expected_identity = (publication_authority or {}).get(
            "candidate_delta_identity"
        ) or candidate_delta_identity(change_set, project_dir=source_dir)
        expected = {
            "project_id": project.id,
            "task_id": task.id,
            "task_execution_id": task_execution_id,
            "candidate_delta_identity": expected_identity,
            "deleted_files": deleted_scope,
        }
        if change_set.get("change_set_id") is not None:
            expected["change_set_id"] = change_set.get("change_set_id")
        mismatched = sorted(
            key for key, value in expected.items() if consent.get(key) != value
        )
        if mismatched:
            raise PathAuthorityError(
                "publication_deletion_consent_mismatch",
                json.dumps(
                    {"task_execution_id": task_execution_id, "mismatched": mismatched},
                    sort_keys=True,
                ),
            )
        if self.db is None:
            return
        actor_id = consent.get("actor_user_id")
        actor = self.db.get(User, actor_id) if actor_id is not None else None
        if destructive_publication_authority_basis(actor, project) is None:
            raise PathAuthorityError(
                "publication_deletion_authority_missing",
                json.dumps(
                    {"task_execution_id": task_execution_id, "actor_user_id": actor_id},
                    sort_keys=True,
                ),
            )
        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .one_or_none()
        )
        if record is None or (record.disposition or "captured") != "captured":
            raise PathAuthorityError(
                "publication_deletion_review_state_changed",
                json.dumps(
                    {
                        "task_execution_id": task_execution_id,
                        "disposition": getattr(record, "disposition", None),
                    },
                    sort_keys=True,
                ),
            )

    def promote_change_set_into_baseline(
        self,
        project: Project,
        task: Task,
        change_set: dict[str, Any],
        *,
        lock_already_held: bool = False,
        deletion_consent: Optional[dict[str, Any]] = None,
        approval: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project)
        task_execution_id = int(change_set["task_execution_id"])
        if lock_already_held:
            # The calling dispatch already owns the canonical-root mutation
            # lock for this project (worker canonical-baseline execution,
            # operation=execute_canonical_root_task). The lock is not
            # reentrant, so re-acquiring here would self-conflict and fail
            # the promotion.
            result = self.promote_change_set_into_baseline_unlocked(
                project,
                task,
                change_set,
                deletion_consent=deletion_consent,
                approval=approval,
            )
        else:
            result = self.canonical_mutations.run_locked(
                project,
                project_root=project_root,
                operation="promote_change_set",
                owner=f"task:{task.id}:execution:{task_execution_id}",
                fn=lambda: self.promote_change_set_into_baseline_unlocked(
                    project,
                    task,
                    change_set,
                    deletion_consent=deletion_consent,
                    approval=approval,
                ),
            )
        self._trigger_engineering_context_generation(project)
        return result

    def promote_change_set_into_baseline_unlocked(
        self,
        project: Project,
        task: Task,
        change_set: dict[str, Any],
        *,
        deletion_consent: Optional[dict[str, Any]] = None,
        approval: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        task_execution_id = int(change_set["task_execution_id"])
        source_dir = self._change_set_source_dir(project, change_set)
        if not source_dir.exists():
            raise FileNotFoundError(
                f"No durable change-set artifact found for task_execution_id={task_execution_id}"
            )
        publication_authority = self._load_publication_authority(
            project=project,
            task=task,
            change_set=change_set,
            source_dir=source_dir,
        )
        self._require_operator_approval(publication_authority, approval)
        self._require_no_known_failure(change_set.get("review_decision"))
        baseline_dir = self.get_project_baseline_dir(project)

        # Preflight every destination before the first copy/delete so one
        # unsafe path cannot leave a partially applied publication behind.
        for relative_path in sorted(
            set(change_set.get("added_files") or [])
            | set(change_set.get("modified_files") or [])
            | set(change_set.get("deleted_files") or [])
        ):
            relative = self._safe_change_set_relative_path(relative_path)
            if relative is not None and not self._destination_is_containable(
                baseline_dir, relative
            ):
                if self.db is None:
                    continue
                raise PathAuthorityError(
                    "publication_destination_symlink",
                    f"unsafe destination contains a symlink: {relative.as_posix()}",
                )
        self._preflight_target_baselines(
            baseline_dir=baseline_dir,
            change_set=change_set,
            publication_authority=publication_authority,
        )
        # The existing preflight reports drift first; consent is checked
        # before the first write either way.
        deleted_scope = self.deletion_scope(change_set)
        if deleted_scope:
            self._require_deletion_consent(
                project=project,
                task=task,
                change_set=change_set,
                deleted_scope=deleted_scope,
                publication_authority=publication_authority,
                source_dir=source_dir,
                consent=deletion_consent,
            )
        baseline_dir.mkdir(parents=True, exist_ok=True)

        # P50-CORE-20: durable intent before the first project write. The
        # caller clears it only after recording the outcome; a crash, a
        # partial write or a failed outcome record leaves it in place, and
        # the project mutation lock then refuses every later writer.
        project_root = self.get_project_root(project)
        write_publication_attempt(
            project_root,
            {
                "schema": "openclaw.publication_attempt.v1",
                "project_id": project.id,
                "task_id": task.id,
                "task_execution_id": task_execution_id,
                "change_set_id": change_set.get("change_set_id"),
                "candidate_delta_identity": (publication_authority or {}).get(
                    "candidate_delta_identity"
                ),
                "added_files": sorted(change_set.get("added_files") or []),
                "modified_files": sorted(change_set.get("modified_files") or []),
                "deleted_files": deleted_scope,
                "started_at": datetime.now(UTC).isoformat(),
            },
        )
        files_copied = 0
        files_deleted = 0
        applied: list[str] = []
        # P50-CORE-20-R1: the destination an operation is writing and its
        # state before the write. An operation can change bytes and then raise,
        # so "nothing recorded as applied" alone does not prove the project is
        # unchanged.
        in_flight: dict[str, Any] = {}
        try:
            for relative_path in sorted(
                set(change_set.get("added_files") or [])
                | set(change_set.get("modified_files") or [])
            ):
                relative = self._safe_change_set_relative_path(relative_path)
                if relative is None:
                    continue
                source_path = (source_dir / relative).resolve()
                try:
                    source_path.relative_to(source_dir.resolve())
                except ValueError:
                    continue
                if not source_path.is_file():
                    continue
                # Defense in depth: capture should already remove executor
                # scaffolding, but promotion must never apply it if an older or
                # hand-built artifact contains the generated AGENTS.md.
                if is_executor_runtime_scaffold(source_path):
                    continue
                if not self._destination_is_containable(baseline_dir, relative):
                    if self.db is None:
                        continue
                    raise PathAuthorityError(
                        "publication_destination_symlink",
                        f"unsafe destination contains a symlink: {relative.as_posix()}",
                    )
                destination = baseline_dir / relative
                in_flight = {
                    "path": destination,
                    "before": _destination_state(destination),
                }
                destination.parent.mkdir(parents=True, exist_ok=True)
                self._copy_publication_file(
                    source_dir,
                    source_path.relative_to(source_dir.resolve()),
                    destination,
                )
                files_copied += 1
                applied.append(f"copied:{relative.as_posix()}")

            for relative_path in sorted(set(change_set.get("deleted_files") or [])):
                relative = self._safe_change_set_relative_path(relative_path)
                if relative is None:
                    continue
                if not self._destination_is_containable(baseline_dir, relative):
                    if self.db is None:
                        continue
                    raise PathAuthorityError(
                        "publication_destination_symlink",
                        f"unsafe destination contains a symlink: {relative.as_posix()}",
                    )
                destination = baseline_dir / relative
                if destination.exists() and destination.is_file():
                    in_flight = {
                        "path": destination,
                        "before": _destination_state(destination),
                    }
                    destination.unlink()
                    files_deleted += 1
                    applied.append(f"deleted:{relative.as_posix()}")
        except Exception as exc:
            if not applied and (
                not in_flight
                or (
                    in_flight["before"][0] in {"absent", "file"}
                    and _destination_state(in_flight["path"]) == in_flight["before"]
                )
            ):
                # Nothing was written: the project is demonstrably unchanged.
                clear_publication_attempt(
                    project_root, task_execution_id=task_execution_id
                )
                raise
            # Preflight passed and the published project already changed. No
            # rollback is attempted; report the exact applied operations so
            # the outcome is unresolved, never mistaken for a refusal. The
            # attempt witness stays and blocks the project.
            raise PathAuthorityError(
                "publication_partially_applied",
                json.dumps(
                    {
                        "task_execution_id": task_execution_id,
                        "applied_count": len(applied),
                        "applied": applied[:50],
                        "in_flight": (
                            str(in_flight["path"].relative_to(baseline_dir))
                            if in_flight
                            else None
                        ),
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                    },
                    sort_keys=True,
                ),
            ) from exc

        return {
            "baseline_path": str(baseline_dir),
            "files_copied": files_copied,
            "files_deleted": files_deleted,
            "source": "change_set_artifact",
            "artifact_path": str(source_dir),
            "task_execution_id": task_execution_id,
            **(
                {
                    "publication_authority": {
                        key: value
                        for key, value in publication_authority.items()
                        if key != "_authority"
                    }
                }
                if publication_authority is not None
                else {}
            ),
        }

    def complete_publication_attempt(
        self, project: Project, *, task_execution_id: int
    ) -> bool:
        """Clear the attempt witness after the caller recorded success."""

        return clear_publication_attempt(
            self.get_project_root(project), task_execution_id=task_execution_id
        )

    def change_set_source_dir(
        self, project: Project, change_set: dict[str, Any]
    ) -> Path:
        return self._change_set_source_dir(project, change_set)

    def _change_set_source_dir(
        self, project: Project, change_set: dict[str, Any]
    ) -> Path:
        """Durable Candidate files, else the captured workspace if it remains."""

        task_execution_id = int(change_set["task_execution_id"])
        source_dir = self._change_set_artifact_files_root(project, task_execution_id)
        if not source_dir.exists():
            target_path = change_set.get("target_path")
            if target_path:
                candidate = Path(str(target_path)).expanduser().resolve()
                if candidate.exists():
                    source_dir = candidate
        return source_dir

    REVIEW_DIFF_MAX_FILES = 50
    REVIEW_DIFF_MAX_FILE_BYTES = 256_000
    REVIEW_DIFF_MAX_CHARS = 300_000

    def _read_review_file(self, root: Optional[Path], relative: Path) -> dict:
        """Read one file for review: bounded, contained, never followed links."""

        if root is None or not root.is_dir():
            return {"status": "unavailable", "sha256": None, "text": None}
        if not self._destination_is_containable(root, relative):
            return {"status": "unsafe_path", "sha256": None, "text": None}
        path = root / relative
        if not path.exists():
            return {"status": "absent", "sha256": None, "text": None}
        if not path.is_file():
            return {"status": "not_a_file", "sha256": None, "text": None}
        if path.stat().st_size > self.REVIEW_DIFF_MAX_FILE_BYTES:
            return {
                "status": "too_large",
                "sha256": self._file_digest(path),
                "text": None,
            }
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if b"\0" in raw:
            return {"status": "binary", "sha256": digest, "text": None}
        try:
            return {"status": "text", "sha256": digest, "text": raw.decode("utf-8")}
        except UnicodeDecodeError:
            return {"status": "binary", "sha256": digest, "text": None}

    def change_set_review_diff(
        self,
        project: Project,
        task: Task,
        change_set: dict[str, Any],
    ) -> dict[str, Any]:
        """Read-only content diff of one Candidate against its own baseline.

        The candidate side is the durable Change Set artifact that publication
        copies. The before side is shown only when its content hash equals the
        accepted Path Authority's baseline hash for that path, the evidence the
        publication preflight already enforces; the pre-run snapshot is tried
        first, then the published file. A published file that has drifted is
        reported, never substituted. After Accept, the originals kept with the
        Change Set are the before side. Nothing is written.
        """

        source_dir = self._change_set_source_dir(project, change_set)
        identity: dict[str, Any] = {"verified": False, "refusal": None}
        authority = None
        try:
            loaded = self._load_publication_authority(
                project=project, task=task, change_set=change_set, source_dir=source_dir
            )
        except PathAuthorityError as exc:
            identity["refusal"] = exc.code
            try:
                loaded = self._load_publication_authority(
                    project=project,
                    task=task,
                    change_set=change_set,
                    source_dir=source_dir,
                    require_candidate_identity=False,
                )
            except PathAuthorityError:
                loaded = None
        else:
            identity["verified"] = loaded is not None
        if loaded is not None:
            authority = loaded.get("_authority")
            identity["candidate_delta_identity"] = loaded.get(
                "candidate_delta_identity"
            )
            identity["authority_identity"] = loaded.get("authority_identity")

        snapshot_path = change_set.get("snapshot_path")
        snapshot_dir = Path(str(snapshot_path)) if snapshot_path else None
        originals_dir = (
            self._change_set_artifact_files_root(
                project, int(change_set["task_execution_id"])
            ).parent
            / ORIGINALS_DIR_NAME
        )
        published_dir = self.get_project_baseline_dir(project)
        candidate_dir = source_dir if source_dir.exists() else None
        # Its files are in the project now; they do not stand in its way.
        accepted = change_set.get("disposition") == "promoted"

        entries = [
            (operation, str(path))
            for operation, key in (
                ("added", "added_files"),
                ("modified", "modified_files"),
                ("deleted", "deleted_files"),
            )
            for path in (change_set.get(key) or [])
        ]
        files: list[dict[str, Any]] = []
        diff_chars = 0
        complete = identity["verified"] and candidate_dir is not None
        for operation, raw_path in entries[: self.REVIEW_DIFF_MAX_FILES]:
            entry: dict[str, Any] = {
                "path": raw_path,
                "change": operation,
                "before": None,
                "candidate": None,
                "diff": None,
                "limitation": None,
            }
            files.append(entry)
            relative = self._safe_change_set_relative_path(raw_path)
            if relative is None:
                entry["limitation"] = "Path is outside the reviewable project scope."
                complete = False
                continue

            before = {"status": "absent", "sha256": None, "text": None}
            if operation != "added":
                grant = (
                    authority.grant_for(declare(relative.as_posix()))
                    if authority
                    else None
                )
                expected = getattr(grant, "baseline_content_hash", None)
                before = {"status": "unavailable", "sha256": None, "text": None}
                for source, root in (
                    ("pre_run_snapshot", snapshot_dir),
                    ("retained_original", originals_dir if accepted else None),
                    ("published_baseline", published_dir),
                ):
                    observed = self._read_review_file(root, relative)
                    if expected and observed["sha256"] == expected:
                        before = {**observed, "source": source}
                        break
                    if source == "published_baseline" and observed["sha256"]:
                        before = {
                            "status": "baseline_changed",
                            "sha256": observed["sha256"],
                            "text": None,
                        }
                if not expected:
                    entry["limitation"] = (
                        "The baseline this candidate was built from cannot be "
                        "identified, so its previous content is not shown."
                    )
                elif before["status"] == "baseline_changed" and accepted:
                    entry["limitation"] = (
                        "The content before this accepted change was not kept."
                    )
                elif before["status"] == "baseline_changed":
                    entry["limitation"] = (
                        "The published file has changed since this candidate's run; "
                        "the content it was built from is no longer available."
                    )
                elif before["status"] == "unavailable":
                    entry["limitation"] = (
                        "The content this candidate was built from is no longer available."
                    )
            elif (
                not accepted
                and self._read_review_file(published_dir, relative)["status"]
                != "absent"
            ):
                entry["limitation"] = (
                    "A file now exists at this path in the published project; "
                    "acceptance would be refused."
                )

            candidate = {"status": "absent", "sha256": None, "text": None}
            if operation != "deleted":
                candidate = self._read_review_file(candidate_dir, relative)
                if candidate["status"] != "text" and entry["limitation"] is None:
                    entry["limitation"] = {
                        "absent": "The candidate file is missing from the retained artifact.",
                        "unavailable": "The retained candidate artifact is unavailable.",
                        "too_large": "The file is too large to display.",
                        "binary": "Binary content is not displayed.",
                    }.get(
                        candidate["status"], "The candidate file cannot be displayed."
                    )

            entry["before"] = {k: before.get(k) for k in ("status", "sha256", "source")}
            entry["candidate"] = {k: candidate[k] for k in ("status", "sha256")}
            texts_ready = (before["status"] in {"text", "absent"}) and (
                candidate["status"] in {"text", "absent"}
            )
            if not texts_ready:
                if entry["limitation"] is None:
                    entry["limitation"] = (
                        "The previous content is too large or binary to display."
                    )
                complete = False
                continue
            before_lines = _text_lines(before["text"] or "")
            candidate_lines = _text_lines(candidate["text"] or "")
            diff_lines = difflib.unified_diff(
                before_lines,
                candidate_lines,
                fromfile=f"baseline/{relative.as_posix()}",
                tofile=f"candidate/{relative.as_posix()}",
            )
            if operation == "modified" and relative.suffix == ".py":
                diff_lines = _name_changed_functions(
                    diff_lines, before_lines, candidate_lines
                )
            diff = "".join(diff_lines)
            if diff_chars + len(diff) > self.REVIEW_DIFF_MAX_CHARS:
                entry["limitation"] = "The review diff size limit was reached."
                complete = False
                continue
            diff_chars += len(diff)
            entry["diff"] = diff

        omitted = max(0, len(entries) - self.REVIEW_DIFF_MAX_FILES)
        deleted_scope = self.deletion_scope(change_set)
        return {
            "task_id": task.id,
            "task_execution_id": int(change_set["task_execution_id"]),
            "change_set_id": change_set.get("change_set_id"),
            "disposition": change_set.get("disposition"),
            "identity": identity,
            "status": "complete" if complete and not omitted else "incomplete",
            "files": files,
            "files_omitted": omitted,
            # The complete deletion scope, never truncated with the content
            # preview. It is confirmable only when the candidate identity that
            # covers every deleted path was verified.
            "deletion_scope": {
                "deleted_files": deleted_scope,
                "count": len(deleted_scope),
                "complete": bool(identity["verified"])
                and all(
                    self._safe_change_set_relative_path(path) is not None
                    for path in deleted_scope
                ),
            },
            "limits": {
                "max_files": self.REVIEW_DIFF_MAX_FILES,
                "max_file_bytes": self.REVIEW_DIFF_MAX_FILE_BYTES,
                "max_diff_chars": self.REVIEW_DIFF_MAX_CHARS,
            },
        }

    def promote_task_into_baseline(
        self, project: Project, task: Task
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project)
        result = self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="promote_task",
            owner=f"task:{task.id}",
            fn=lambda: self.promote_task_into_baseline_unlocked(project, task),
        )
        self._trigger_engineering_context_generation(project)
        return result

    def _trigger_engineering_context_generation(self, project: Project) -> None:
        """Run the post-Promotion hook without changing Promotion success."""

        try:
            from app.services.engineering_context import EngineeringContextService

            result = EngineeringContextService().generate_for_promotion(
                self.get_project_root(project)
            )
            logger.info(
                "[ENGINEERING_CONTEXT] promotion_hook_result project_id=%s result=%s",
                project.id,
                {key: value for key, value in result.items() if key != "source"},
            )
        except Exception as exc:
            # Context generation is a separate lifecycle concern. A successful
            # canonical Promotion must remain successful if the hook fails.
            logger.exception(
                "[ENGINEERING_CONTEXT] promotion_hook_failed project_id=%s reason=%s",
                project.id,
                str(exc)[:240],
            )

    def _task_workspace_source(self, project: Project, task: Task) -> Path:
        project_root = self.get_project_root(project).resolve()
        source_dir = (project_root / task.task_subfolder).resolve()
        if not source_dir.is_relative_to(project_root):
            raise PathAuthorityError(
                "publication_source_unsafe",
                f"task workspace resolves outside the project: {task.task_subfolder}",
            )
        return source_dir

    def promote_task_into_baseline_unlocked(
        self,
        project: Project,
        task: Task,
        *,
        enforce_publication_authority: bool = True,
    ) -> dict[str, Any]:
        baseline_dir = self.get_project_baseline_dir(project)
        if not task.task_subfolder:
            return {"baseline_path": str(baseline_dir), "files_copied": 0}

        source_dir = self._task_workspace_source(project, task)
        if not source_dir.exists():
            return {"baseline_path": str(baseline_dir), "files_copied": 0}

        publication_authority = None
        if enforce_publication_authority:
            publication_authority = self._load_task_workspace_publication_authority(
                project=project,
                task=task,
                source_dir=source_dir,
                target_dir=baseline_dir,
            )
        baseline_dir.mkdir(parents=True, exist_ok=True)

        files_copied = self._copy_tree_into_target(
            project=project,
            source_dir=source_dir,
            target_dir=baseline_dir,
            overwrite=True,
        )
        result = {"baseline_path": str(baseline_dir), "files_copied": files_copied}
        if publication_authority is not None:
            result["publication_authority"] = {
                key: value
                for key, value in publication_authority.items()
                if key != "_authority"
            }
        return result

    def rebuild_project_baseline(self, project: Project) -> dict[str, Any]:
        project_root = self.get_project_root(project)
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="rebuild_baseline",
            owner=f"project:{project.id}",
            fn=lambda: self.rebuild_project_baseline_unlocked(project),
        )

    def rebuild_project_baseline_unlocked(self, project: Project) -> dict[str, Any]:
        baseline_dir = self.get_project_baseline_dir(project)
        merged_tasks = [
            task
            for task in self.get_project_tasks(project.id)
            if getattr(task, "task_subfolder", None)
            and getattr(task, "workspace_status", None) == "promoted"
        ]
        # Refuse an unsafe source before the baseline is cleared.
        for task in merged_tasks:
            self._iter_copy_candidates(
                project, self._task_workspace_source(project, task)
            )

        baseline_dir.mkdir(parents=True, exist_ok=True)
        self.ensure_project_gitignore_guard(project)
        self.clear_project_root_baseline_contents(project)

        applied_tasks = []
        total_files = 0
        for task in merged_tasks:
            result = self.promote_task_into_baseline_unlocked(
                project, task, enforce_publication_authority=False
            )
            applied_tasks.append(
                {
                    "task_id": task.id,
                    "title": task.title,
                    "files_copied": result["files_copied"],
                }
            )
            total_files += result["files_copied"]
        self.ensure_project_gitignore_guard(project)

        return {
            "baseline_path": str(baseline_dir),
            "promoted_task_count": len(
                [
                    task
                    for task in merged_tasks
                    if getattr(task, "workspace_status", None) == "promoted"
                ]
            ),
            "merged_task_count": len(merged_tasks),
            "files_copied": total_files,
            "applied_tasks": applied_tasks,
        }

    def clear_project_root_baseline_contents(self, project: Project) -> None:
        project_root = self.get_project_root(project)
        task_subfolders = {
            task.task_subfolder
            for task in self.get_project_tasks(project.id)
            if getattr(task, "task_subfolder", None)
        }
        preserved_names = set(HYDRATION_EXCLUDED_NAMES)
        preserved_names.add(LEGACY_BASELINE_DIR_NAME)
        preserved_names.add(".gitignore")
        preserved_names.update(task_subfolders)

        for child in project_root.iterdir():
            if child.name in preserved_names:
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)

    def count_baseline_files(self, project: Project, baseline_dir: Path) -> int:
        if not baseline_dir.exists():
            return 0

        project_root = self.get_project_root(project).resolve()
        task_subfolders = {
            task.task_subfolder
            for task in self.get_project_tasks(project.id)
            if getattr(task, "task_subfolder", None)
        }
        count = 0
        for path in baseline_dir.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(baseline_dir)
            if baseline_dir.resolve() == project_root and relative.parts:
                first_part = relative.parts[0]
                if (
                    first_part in task_subfolders
                    or first_part in HYDRATION_EXCLUDED_NAMES
                    or first_part == LEGACY_BASELINE_DIR_NAME
                ):
                    continue
            count += 1
        return count

    def get_project_baseline_overview(
        self, project: Optional[Project]
    ) -> dict[str, Any]:
        if not project:
            return {
                "exists": False,
                "path": None,
                "file_count": 0,
                "promoted_task_count": 0,
            }

        baseline_dir = self.get_project_baseline_dir(project)
        legacy_dir = self.get_legacy_project_baseline_dir(project)
        file_count = self.count_baseline_files(project, baseline_dir)
        if file_count == 0 and legacy_dir.exists():
            file_count = self.count_baseline_files(project, legacy_dir)
        promoted_task_count = (
            self.db.query(Task)
            .filter(
                Task.project_id == project.id,
                Task.workspace_status == "promoted",
            )
            .count()
        )
        return {
            "exists": file_count > 0,
            "path": str(
                baseline_dir
                if baseline_dir.exists() or not legacy_dir.exists()
                else legacy_dir
            ),
            "file_count": file_count,
            "promoted_task_count": promoted_task_count,
        }

    def _task_workspace_owned_by_continuation(self, task_id: int) -> bool:
        """Return whether a live continuation still owns this task's workspace.

        Attempt status alone cannot answer this: an attempt can be failed or
        pending while the canonical lifecycle says autonomous continuation
        still owns the Session generation.
        """

        sessions = (
            self.db.query(SessionModel)
            .join(SessionTask, SessionTask.session_id == SessionModel.id)
            .filter(
                SessionTask.task_id == task_id,
                SessionModel.deleted_at.is_(None),
            )
            .all()
        )
        return any(
            autonomous_continuation_owns_generation(session) for session in sessions
        )

    def cleanup_retained_task_workspaces(
        self,
        project: Project,
        *,
        dry_run: bool = True,
        include_ready: bool = False,
        include_changes_requested: bool = False,
        include_blocked: bool = True,
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        if dry_run:
            return self.cleanup_retained_task_workspaces_unlocked(
                project,
                dry_run=dry_run,
                include_ready=include_ready,
                include_changes_requested=include_changes_requested,
                include_blocked=include_blocked,
                project_root=project_root,
            )
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="cleanup_retained_workspaces",
            owner=f"project:{project.id}",
            fn=lambda: self.cleanup_retained_task_workspaces_unlocked(
                project,
                dry_run=dry_run,
                include_ready=include_ready,
                include_changes_requested=include_changes_requested,
                include_blocked=include_blocked,
                project_root=project_root,
            ),
        )

    def cleanup_retained_task_workspaces_unlocked(
        self,
        project: Project,
        *,
        dry_run: bool = True,
        include_ready: bool = False,
        include_changes_requested: bool = False,
        include_blocked: bool = True,
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        project_root = project_root or self.get_project_root(project).resolve()
        archived_at = datetime.now(UTC)
        archive_root = (
            project_root
            / RETAINED_WORKSPACE_ARCHIVE_ROOT
            / archived_at.strftime("%Y%m%d-%H%M%S")
        )
        eligible_statuses: set[str] = set()
        if include_ready:
            eligible_statuses.add("ready")
        if include_changes_requested:
            eligible_statuses.add("changes_requested")
        if include_blocked:
            eligible_statuses.add("blocked")

        candidates: list[dict[str, Any]] = []
        deleted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for task in self.get_project_tasks(project.id):
            task_subfolder = getattr(task, "task_subfolder", None)
            workspace_status = getattr(task, "workspace_status", None) or "unknown"
            task_status = getattr(task, "status", None)
            if not task_subfolder:
                continue
            workspace_dir = (project_root / task_subfolder).resolve()
            record = {
                "task_id": task.id,
                "title": task.title,
                "workspace_status": workspace_status,
                "task_status": getattr(task_status, "value", str(task_status)),
                "task_subfolder": task_subfolder,
                "path": str(workspace_dir),
                "exists": workspace_dir.exists(),
            }
            archive_dir = (
                archive_root / f"task-{task.id}-{workspace_dir.name}"
            ).resolve()
            record["archive_path"] = str(archive_dir)
            if workspace_status == "promoted":
                skipped.append({**record, "reason": "promoted_workspace"})
                continue
            if task_status == TaskStatus.RUNNING:
                skipped.append({**record, "reason": "running_task"})
                continue
            if self._task_workspace_owned_by_continuation(task.id):
                # A failed or pending attempt is not the end of logical work:
                # a live continuation still needs this workspace.
                skipped.append({**record, "reason": "session_continuation_live"})
                continue
            if workspace_status not in eligible_statuses:
                skipped.append({**record, "reason": "status_not_selected"})
                continue
            if not workspace_dir.exists():
                skipped.append({**record, "reason": "workspace_missing"})
                continue
            if workspace_dir.parent != project_root:
                skipped.append({**record, "reason": "not_direct_project_child"})
                continue
            if (
                workspace_dir.name in HYDRATION_EXCLUDED_NAMES
                or workspace_dir.name == LEGACY_BASELINE_DIR_NAME
            ):
                skipped.append({**record, "reason": "reserved_workspace_name"})
                continue
            candidates.append(record)
            if not dry_run:
                archive_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(workspace_dir), str(archive_dir))
                task.task_subfolder = None
                task.workspace_status = "not_created"
                task.promoted_at = None
                task.promotion_note = f"Archived retained workspace at {archive_dir}"
                task.updated_at = archived_at
                deleted.append(record)

        if not dry_run and deleted:
            self.db.commit()

        return {
            "project_id": project.id,
            "project_root": str(project_root),
            "dry_run": dry_run,
            "archive_root": str(archive_root),
            "selected_statuses": sorted(eligible_statuses),
            "candidate_count": len(candidates),
            "deleted_count": len(deleted),
            "candidates": candidates,
            "deleted": deleted,
            "skipped": skipped,
        }

    def archive_promoted_task_workspace(
        self,
        project: Project,
        task: Task,
        *,
        reason: str = "auto_published_to_baseline",
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="archive_promoted_workspace",
            owner=f"task:{task.id}",
            fn=lambda: self.archive_promoted_task_workspace_unlocked(
                project,
                task,
                reason=reason,
                project_root=project_root,
            ),
        )

    def archive_promoted_task_workspace_unlocked(
        self,
        project: Project,
        task: Task,
        *,
        reason: str = "auto_published_to_baseline",
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        project_root = project_root or self.get_project_root(project).resolve()
        task_subfolder = getattr(task, "task_subfolder", None)
        if not task_subfolder:
            return {"archived": False, "reason": "task_has_no_workspace"}

        workspace_dir = (project_root / task_subfolder).resolve()
        archive_root = (project_root / PROMOTED_WORKSPACE_ARCHIVE_ROOT).resolve()
        if workspace_dir == archive_root or workspace_dir.is_relative_to(archive_root):
            task.workspace_status = "promoted"
            task.promoted_at = getattr(task, "promoted_at", None) or datetime.now(UTC)
            return {
                "archived": False,
                "reason": "already_archived",
                "path": str(workspace_dir),
            }
        if not workspace_dir.exists():
            task.workspace_status = "promoted"
            task.promoted_at = getattr(task, "promoted_at", None) or datetime.now(UTC)
            return {
                "archived": False,
                "reason": "workspace_missing",
                "path": str(workspace_dir),
            }
        if workspace_dir.parent != project_root:
            task.workspace_status = "promoted"
            task.promoted_at = getattr(task, "promoted_at", None) or datetime.now(UTC)
            return {
                "archived": False,
                "reason": "not_direct_project_child",
                "path": str(workspace_dir),
            }
        if (
            workspace_dir.name in HYDRATION_EXCLUDED_NAMES
            or workspace_dir.name == LEGACY_BASELINE_DIR_NAME
        ):
            return {
                "archived": False,
                "reason": "reserved_workspace_name",
                "path": str(workspace_dir),
            }

        archived_at = datetime.now(UTC)
        archive_dir = (
            archive_root
            / archived_at.strftime("%Y%m%d-%H%M%S")
            / f"task-{task.id}-{workspace_dir.name}"
        ).resolve()
        archive_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(workspace_dir), str(archive_dir))

        archive_subfolder = archive_dir.relative_to(project_root).as_posix()
        existing_note = (getattr(task, "promotion_note", None) or "").strip()
        archive_note = f"Archived promoted workspace at {archive_dir} after {reason}"
        task.task_subfolder = archive_subfolder
        task.workspace_status = "promoted"
        task.promoted_at = archived_at
        task.promotion_note = (
            f"{existing_note}\n{archive_note}" if existing_note else archive_note
        )
        task.updated_at = archived_at
        return {
            "archived": True,
            "reason": reason,
            "path": str(workspace_dir),
            "archive_path": str(archive_dir),
            "task_subfolder": archive_subfolder,
        }

    def archive_task_workspace_for_repair_rerun(
        self,
        project: Project,
        task: Task,
        *,
        reason: str = "changes_requested_repair_rerun",
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="archive_repair_workspace",
            owner=f"task:{task.id}",
            fn=lambda: self.archive_task_workspace_for_repair_rerun_unlocked(
                project,
                task,
                reason=reason,
                project_root=project_root,
            ),
        )

    def archive_task_workspace_for_repair_rerun_unlocked(
        self,
        project: Project,
        task: Task,
        *,
        reason: str = "changes_requested_repair_rerun",
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        project_root = project_root or self.get_project_root(project).resolve()
        task_subfolder = getattr(task, "task_subfolder", None)
        if not task_subfolder:
            return {"archived": False, "reason": "task_has_no_workspace"}

        workspace_dir = (project_root / task_subfolder).resolve()
        # Repair-rerun archiving is workspace bookkeeping only. The active
        # review (workspace_status) and the Operator note (promotion_note) are
        # request-changes authority inputs and must not change here; the
        # archive location is recorded in the caller's log metadata instead.
        if not workspace_dir.exists():
            task.task_subfolder = None
            return {
                "archived": False,
                "reason": "workspace_missing",
                "path": str(workspace_dir),
            }
        if workspace_dir.parent != project_root:
            return {
                "archived": False,
                "reason": "not_direct_project_child",
                "path": str(workspace_dir),
            }
        if (
            workspace_dir.name in HYDRATION_EXCLUDED_NAMES
            or workspace_dir.name == LEGACY_BASELINE_DIR_NAME
        ):
            return {
                "archived": False,
                "reason": "reserved_workspace_name",
                "path": str(workspace_dir),
            }

        archived_at = datetime.now(UTC)
        archive_dir = (
            project_root
            / REQUESTED_CHANGES_ARCHIVE_ROOT
            / archived_at.strftime("%Y%m%d-%H%M%S")
            / f"task-{task.id}-{workspace_dir.name}"
        ).resolve()
        archive_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(workspace_dir), str(archive_dir))

        task.task_subfolder = None
        task.promoted_at = None
        task.updated_at = archived_at
        return {
            "archived": True,
            "reason": reason,
            "path": str(workspace_dir),
            "archive_path": str(archive_dir),
        }

    def restore_archived_task_workspace(
        self,
        project: Project,
        task: Task,
        *,
        archive_path: str,
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="restore_archived_workspace",
            owner=f"task:{task.id}",
            fn=lambda: self.restore_archived_task_workspace_unlocked(
                project,
                task,
                archive_path=archive_path,
                project_root=project_root,
            ),
        )

    def restore_archived_task_workspace_unlocked(
        self,
        project: Project,
        task: Task,
        *,
        archive_path: str,
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        project_root = project_root or self.get_project_root(project).resolve()
        archive_dir = Path(archive_path).expanduser().resolve()
        allowed_roots = [
            (project_root / RETAINED_WORKSPACE_ARCHIVE_ROOT).resolve(),
            (project_root / REQUESTED_CHANGES_ARCHIVE_ROOT).resolve(),
        ]
        if not any(
            archive_dir == root or archive_dir.is_relative_to(root)
            for root in allowed_roots
        ):
            raise ValueError("archive path is outside this project's workspace archive")
        if not archive_dir.exists() or not archive_dir.is_dir():
            raise ValueError("archive path does not exist")
        if getattr(task, "task_subfolder", None):
            raise ValueError("task already has an active workspace")

        raw_name = archive_dir.name
        prefix = f"task-{task.id}-"
        restored_name = (
            raw_name[len(prefix) :] if raw_name.startswith(prefix) else raw_name
        )
        restored_name = restored_name.strip() or f"task-{task.id}-restored"
        target_dir = (project_root / restored_name).resolve()
        if target_dir.parent != project_root:
            raise ValueError("restored workspace name would escape project root")
        if target_dir.exists():
            suffix = int(datetime.now(UTC).timestamp())
            target_dir = (project_root / f"{restored_name}-restored-{suffix}").resolve()

        shutil.move(str(archive_dir), str(target_dir))
        task.task_subfolder = target_dir.name
        task.workspace_status = self.infer_workspace_status(task)
        task.updated_at = datetime.now(UTC)
        db_note = (getattr(task, "promotion_note", None) or "").strip()
        task.promotion_note = (
            f"{db_note}\nRestored archived workspace from {archive_dir}"
            if db_note
            else f"Restored archived workspace from {archive_dir}"
        )
        self.db.commit()
        self.db.refresh(task)
        return {
            "restored": True,
            "task_id": task.id,
            "archive_path": str(archive_dir),
            "workspace_path": str(target_dir),
            "task_subfolder": task.task_subfolder,
            "workspace_status": task.workspace_status,
        }

    def infer_workspace_status(self, task: Task) -> str:
        current_status = getattr(task, "workspace_status", None)
        if current_status == "changes_requested":
            return "changes_requested"
        if getattr(task, "promoted_at", None) or current_status == "promoted":
            return "promoted"
        if not getattr(task, "task_subfolder", None):
            return "not_created"
        if task.status == TaskStatus.DONE:
            return "ready"
        if task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
            return "blocked"
        if task.status == TaskStatus.RUNNING:
            return "in_progress"
        return "isolated"
