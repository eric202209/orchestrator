"""P43-PRODUCT-22-C2-C2B: minimum authorized Sandbox execution Gateway.

Gateway execution is gated to a reviewed C2 mode
(``WORKER_BRIDGE_MODE=c2b-sandbox`` plus either the disposable evaluator
contract or the protected-product Topology C contract).
Outside that mode no containment boundary exists: provider-native execution
is refused unless a protected adapter owns it, and (P46B-01) every local
channel that would run workspace-controlled code refuses unless the caller
holds the explicit in-process trusted grant
(``trusted_local_workspace_execution``) used only by provider-free regression
fixtures. Structured file ops and read-only inspection remain admitted.
Inside C2 mode, two operations are routed:
a self-contained ``python -c 'import sys; sys.exit(<int>)'`` verification
command (C2-C2B), and (P43-PRODUCT-23A) an admitted pytest command or the
candidate-validation compile check, run over a bounded, digest-bound snapshot
of the Worker-owned Task workspace. Structured file ops stay Worker-side under
Path Authority (``c2_structured_file_ops_authority_check``). Every other
local execution route refuses (``refuse_local_execution``); no route falls
back to local execution when the Host refuses, times out, or is unavailable.

Authority comes only from the trusted Worker lifecycle context (TaskExecution
row claimed by this process) and is re-read from the database before dispatch
and again before a result is returned. Model content supplies only the script.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import logging
import os
from pathlib import Path
import secrets
import stat
import shlex
import socket
import sys
import threading
import re
import time
import uuid
from typing import Any, Callable, Iterator, Sequence

from app.services.agents.subprocess_lifecycle import (
    register_forced_termination_cleanup,
)
from app.services.sandbox_bridge.authorization import (
    AUTHORIZATION_VERSION,
    execution_ref,
    input_sha256,
    operation_sha256,
)
from app.services.sandbox_bridge.contract import (
    MAX_PYTEST_ARGS,
    MAX_SNAPSHOT_FILES,
    MAX_TIMEOUT_SECONDS,
    PREVIOUS_CAPACITY,
    PROFILE,
    PYTEST_PROFILE,
    TYPE_CHECK_PROFILE,
    ExecutionRequest,
    ExecutionResult,
    RequestRejected,
    SnapshotCapacity,
    decode_workspace_snapshot,
    encode_tool_invocation,
    validate_snapshot_path,
)
from app.services.sandbox_bridge.transport import RequestNotSubmitted, SandboxClient
from app.services.orchestration.execution.sandbox_dependencies import (
    DEPENDENCY_DIR,
    SnapshotRules,
    configured_test_path,
    project_environment,
    runner_option_override,
    unavailable_dependency,
)
from app.services.orchestration.worker_boundary import (
    normal_product_contained_execution_mode,
    protected_product_execution_mode,
)

logger = logging.getLogger(__name__)

C2_BRIDGE_MODE = "c2b-sandbox"
AUTHORIZATION_TTL_SECONDS = 20
# C2-C3A: for a caller that holds the SQLite writer lock across this call.
# Worst-case hold is connect (2 s) + epoch reply (5 s) + timeout + 10 s response
# wait; with this cap it stays below the 30 s SQLite busy_timeout, so a
# concurrent cancellation waits instead of failing with "database is locked".
# Not a cancellation mechanism.
C2_SANDBOX_TIMEOUT_CAP_SECONDS = 10
# Without the lock nobody waits for the run. The Launcher itself allows 120 s.
C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS = 60
_BUSY_POLL_SECONDS = 2
# What the Launcher may need to end a run that used its whole time.
_STOP_GRACE_SECONDS = 3
# Refusals that mean the contained route itself was unavailable, as opposed
# to a policy, authority or request refusal (P47-CORE-22 attribution).
SANDBOX_INFRASTRUCTURE_REFUSALS = frozenset(
    {
        "host_unavailable",
        "sandbox_bridge_unconfigured",
        "sandbox_bridge_key_unavailable",
        "unavailable",
        "internal_error",
        "cancelled",
    }
)


def sandbox_c2_mode_enabled() -> bool:
    mode = os.environ.get("WORKER_ISOLATION_MODE", "").strip()
    if mode == "disposable":
        # Preserve the existing evaluator fixture/runtime gate. Its complete
        # admission is enforced by the Worker/Celery boundary before work.
        return os.environ.get("WORKER_BRIDGE_MODE", "").strip() == C2_BRIDGE_MODE
    if mode == "protected-product":
        return protected_product_execution_mode(os.environ)
    if mode == "":
        return normal_product_contained_execution_mode(os.environ)
    return False


class SandboxLocalExecutionRefused(RuntimeError):
    """A model-influenced local execution route is not authorized."""

    failure_category = "execution_route_refused"


class SandboxLateResult(RuntimeError):
    """The command was submitted, but its attempt lost authority meanwhile."""


_PROVIDER_NATIVE_EXECUTION_ROLES = frozenset({"execution", "debug_repair", "repair"})


def require_protected_provider_execution(
    *,
    backend_name: str,
    backend_role: str | None,
    supports_tool_execution: bool,
) -> None:
    """Refuse provider-native tools until a protected adapter owns the call.

    Runtime Workspace binding, git shims, structured command admission, and
    Change Set review are application controls; none is an OS containment
    boundary for model-generated code. The checked-in C2 Gateway currently
    owns only its bounded Python/pytest operations, so provider-native tools
    must not silently fall back to the ordinary Worker subprocess path.
    Planning and structured-provider execution do not use this native-tool
    route and remain admitted by their own contracts.
    """

    role = str(backend_role or "").strip()
    if not supports_tool_execution or role not in _PROVIDER_NATIVE_EXECUTION_ROLES:
        return
    backend = str(backend_name or "").strip() or "unknown"
    raise SandboxLocalExecutionRefused(
        "generated_code_containment_required:provider_native_tool_execution:"
        f"backend={backend}:role={role}"
    )


LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE = "generated_code_containment_unavailable"

_trusted_local_execution_lock = threading.Lock()
_trusted_local_execution_depth = 0


@contextmanager
def trusted_local_workspace_execution() -> Iterator[None]:
    """P46B-01: explicit in-process grant for reviewed provider-free fixtures.

    No environment variable, setting, Task/Plan field, provider response or
    workspace file reaches this grant; only Python code that enters this
    context does, and no production module does. It never applies in C2 mode,
    where the Gateway remains the only executable route.
    """

    global _trusted_local_execution_depth
    with _trusted_local_execution_lock:
        _trusted_local_execution_depth += 1
    try:
        yield
    finally:
        with _trusted_local_execution_lock:
            _trusted_local_execution_depth -= 1


def local_workspace_execution_admitted() -> bool:
    """Whether a local subprocess may run workspace-controlled code.

    Outside C2 mode there is no containment boundary for generated code, so
    only the explicit trusted grant admits it. Inside C2 mode the Gateway owns
    execution and local execution is never admitted.
    """

    if sandbox_c2_mode_enabled():
        return False
    return _trusted_local_execution_depth > 0


def refuse_local_execution(route: str, *, executes_workspace_code: bool = True) -> None:
    """Refuse a local execution route that the active boundary cannot contain.

    ``executes_workspace_code=False`` marks a route (the runtime reasoning
    dispatch) that runs no workspace code itself; it keeps the C2-only refusal.
    """

    if sandbox_c2_mode_enabled():
        raise SandboxLocalExecutionRefused(
            f"c2_sandbox_mode_refuses_local_execution:{route}"
        )
    if executes_workspace_code and not local_workspace_execution_admitted():
        raise SandboxLocalExecutionRefused(
            f"{LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE}:{route}"
        )


_WORKER_WORKSPACE_ROOT_ENV = ("WORKSPACE_ROOT", "RUNTIME_ROOT")
_WORKER_PROTECTED_ROOT_ENV = (
    "WORKER_APP_ROOT",
    "WORKER_SOURCE_ROOT",
    "WORKER_DATABASE_DIR",
    "WORKER_IDENTITY_ROOT",
    "WORKER_CHECKPOINT_DIR",
    "CHECKPOINT_DIR",
)


def _env_paths(names: tuple[str, ...]) -> list[Path]:
    paths = []
    for name in names:
        value = os.environ.get(name, "").strip()
        if value and os.path.isabs(value):
            paths.append(Path(value).resolve())
    return paths


def c2_structured_file_ops_authority_check(
    project_dir: Path,
    *,
    accepted_path_authority: Any,
    authority_check: Callable[[], str | None] | None,
    attempt_context: "SandboxExecutionContext | None",
) -> Callable[[], str | None] | None:
    """P43-PRODUCT-23A: admit Worker-side structured file ops in C2 mode.

    Outside C2 mode returns ``authority_check`` unchanged. Inside it the
    existing deterministic executor may mutate only the Worker-owned Task
    workspace, and only with an accepted Path Authority plus the caller's
    mutation reservation and this attempt's live claim; the returned check
    re-verifies both immediately before every op. No shell or interpreter is
    involved. Refusal raises ``SandboxLocalExecutionRefused``.
    """

    if not sandbox_c2_mode_enabled():
        return authority_check

    def refuse(reason: str) -> None:
        raise SandboxLocalExecutionRefused(
            f"c2_sandbox_mode_refuses_local_execution:structured_file_ops:{reason}"
        )

    if accepted_path_authority is None:
        refuse("path_authority_missing")
    if authority_check is None or attempt_context is None:
        refuse("attempt_authority_missing")
    workspace = Path(project_dir).resolve()
    roots = _env_paths(_WORKER_WORKSPACE_ROOT_ENV)
    if not any(root in workspace.parents for root in roots):
        refuse("workspace_not_worker_owned")
    for protected in _env_paths(_WORKER_PROTECTED_ROOT_ENV):
        if (
            protected == workspace
            or protected in workspace.parents
            or workspace in protected.parents
        ):
            refuse("workspace_overlaps_worker_authority")
    try:
        resolve_attempt_authority(attempt_context)
    except SandboxAuthorityError as exc:
        refuse(exc.reason)

    def check() -> str | None:
        lost = authority_check()
        if lost is not None:
            return lost
        try:
            resolve_attempt_authority(attempt_context)
        except SandboxAuthorityError as exc:
            return exc.reason
        return None

    return check


@dataclass(frozen=True)
class SandboxExecutionContext:
    """Trusted identifiers held by the Worker lifecycle, never by the model."""

    db: Any
    task_execution_id: int
    session_id: int
    task_id: int
    session_instance_id: str | None
    # What a candidate command run under this context verifies.
    verification_stage: str = "completion"
    # No run of this attempt starts or lasts beyond it; None leaves only the caps.
    deadline_at: datetime | None = None


# Bound by the Worker lifecycle around completion so candidate validation can
# reach the Gateway without carrying identifiers through every Validator call.
_BOUND_CONTEXT: ContextVar[SandboxExecutionContext | None] = ContextVar(
    "c2_bound_sandbox_execution_context", default=None
)


@contextmanager
def bound_sandbox_execution_context(
    context: SandboxExecutionContext | None,
) -> Iterator[None]:
    token = _BOUND_CONTEXT.set(context)
    try:
        yield
    finally:
        _BOUND_CONTEXT.reset(token)


def current_sandbox_execution_context() -> SandboxExecutionContext | None:
    return _BOUND_CONTEXT.get()


def sandbox_candidate_operation(
    command: str, project_dir: Path
) -> tuple[str, list[str]] | None:
    """The Sandbox tool and arguments for a candidate command, else None.

    The single admission list for C2 candidate commands: admitted pytest and
    the exact compileall shape. None means the Sandbox cannot run it.
    """

    args = sandbox_pytest_arguments(command, Path(project_dir))
    if args is not None:
        return "pytest", args
    args = sandbox_compileall_paths(command, Path(project_dir))
    return ("compileall", args) if args is not None else None


def _retain_candidate_run(
    context: SandboxExecutionContext, evidence: dict[str, Any]
) -> None:
    """Add a finished run to the attempt's step verification journal.

    Observation only: losing the record never changes the run's result.
    """

    from app.models import Task
    from app.services.orchestration.state.persistence import (
        append_verification_execution_evidence,
    )
    from app.services.workspace.control_state_paths import (
        project_control_state_location,
    )
    from app.services.workspace.system_settings import get_effective_runtime_root

    try:
        project_id = (
            context.db.query(Task.project_id)
            .filter(Task.id == context.task_id)
            .scalar()
        )
        if type(project_id) is not int:
            raise LookupError("project_missing")
        append_verification_execution_evidence(
            project_dir=project_control_state_location(
                get_effective_runtime_root(context.db), project_id, db=context.db
            ),
            project_id=project_id,
            session_id=context.session_id,
            task_id=context.task_id,
            task_execution_id=context.task_execution_id,
            evidence={**evidence, "verification_stage": context.verification_stage},
        )
    except Exception as exc:
        logger.warning(
            "[C2_SANDBOX] verification evidence was not retained: %s",
            type(exc).__name__,
        )


def execute_candidate_command_in_sandbox(
    *,
    project_dir: Path,
    command: str,
    timeout_seconds: int,
    report_outcomes: bool = False,
) -> tuple[int | None, str]:
    """C2 candidate validation: admitted pytest only, through the Gateway.

    Same contract as ``candidate_checks._execute_command``: ``None`` return
    code means timeout. Anything not runnable in the Sandbox raises OSError,
    which callers already record as a process that never started (a failed
    check, never a pass and never a local fallback).
    """

    operation = sandbox_candidate_operation(command, Path(project_dir))
    if operation is None:
        raise OSError("sandbox_gateway_refused:unsupported_operation")
    context = current_sandbox_execution_context()
    if context is None:
        raise OSError("sandbox_gateway_refused:trusted_execution_context_missing")
    return run_contained_tool(
        context,
        *operation,
        Path(project_dir),
        timeout_seconds,
        command=command,
        report_outcomes=report_outcomes,
    )


# The Sandbox's working directory, where a test that changes directory makes
# pytest report absolute paths. They name files of the project.
_CONTAINED_SOURCE_PATH = re.compile(r"(?<![\w./-])/ws/src/(?=[\w.])")
# Where the project's installed packages are unpacked for one run.
_UNPACKED_PACKAGE_PATH = re.compile(r"(?<![\w.-])(?:/[\w.-]+)*/sandbox-packages/")


# pytest's own report of a test that is still running (faulthandler_timeout).
_HANG_REPORT = re.compile(r"^Timeout \(\d+:\d\d:\d\d(?:\.\d+)?\)!$", re.MULTILINE)
_HANG_FRAME = re.compile(
    r'^  File "/ws/src/(?!\.|sandbox_)([^"]+)", line (\d+) in (\S+)$', re.MULTILINE
)


_HANG_REPORT_OPTION = "faulthandler_timeout"
_HANG_THREAD = re.compile(r"^(?:Current t|T)hread .*:$", re.MULTILINE)


def _hang_report_failed(result: ExecutionResult | None) -> bool:
    """Whether pytest stopped because its hang report could not start."""

    return result is not None and any(
        line.startswith("INTERNALERROR>")
        and line.endswith("RuntimeError: unable to start watchdog thread")
        for line in f"{result.stdout}\n{result.stderr}".splitlines()
    )


def _hanging_test(output: str) -> str:
    """The test a stopped run was in, as the failure record pytest never wrote."""

    report = _HANG_REPORT.search(output)
    if report is None:
        return ""
    # Every thread is listed on its own; the test runs in one of them. Most
    # recent call first; the test is the outermost frame that is one.
    for thread in reversed(_HANG_THREAD.split(output[report.end() :])):
        frames = _HANG_FRAME.findall(thread)
        tests = [i for i, frame in enumerate(frames) if frame[2].startswith("test")]
        if tests:
            break
    else:
        return ""
    calls = frames[tests[-1] :: -1]
    path, line, _ = calls[-1]
    return "\n".join(
        [
            "=== FAILURES ===",
            f"____ {calls[0][2]} ____",
            *(f"{path}:{line}: in {name}" for path, line, name in calls[-6:]),
            "E   Timeout: this test never finished; it was still here when stopped",
            f"{path}:{line}: Timeout",
        ]
    )


def contained_output(result: ExecutionResult) -> str:
    """Stdout and stderr of one run, naming project files as the project does."""

    output = "\n".join(
        part for part in (result.stdout.strip(), result.stderr.strip()) if part
    )
    if result.execution_status == "TIMEOUT" and (hanging := _hanging_test(output)):
        output = hanging
    elif result.truncated:
        output += "\n[output cut at the Sandbox limit; the rest is missing]"
    output = _UNPACKED_PACKAGE_PATH.sub(f"{DEPENDENCY_DIR}/", output)
    return _CONTAINED_SOURCE_PATH.sub("", output)


def run_contained_tool(
    context: SandboxExecutionContext,
    tool: str,
    args: list[str],
    project_dir: Path,
    timeout_seconds: int,
    *,
    command: str | None = None,
    report_outcomes: bool = False,
    packages: bytes | None = None,
    only: Callable[[str], bool] | None = None,
) -> tuple[int | None, str]:
    """One recorded Sandbox run of admitted arguments; raises as above.

    With ``report_outcomes`` pytest runs every selected test and its output ends
    with the line that ``baseline_comparison.parse_report`` reads. ``packages`` and
    ``only`` belong to the type check (``execute_type_check``).
    """

    try:
        gateway = SandboxExecutionGateway.from_environment()
    except SandboxAuthorityError as exc:
        raise OSError(f"sandbox_gateway_refused:{exc.reason}") from None
    started_at = datetime.now(UTC).isoformat()
    if packages is not None:
        outcome = gateway.execute_type_check(
            context,
            args,
            Path(project_dir),
            max(1, int(timeout_seconds)),
            packages=packages,
            only=only,
        )
    else:
        outcome = gateway.execute_pytest(
            context,
            args,
            Path(project_dir),
            max(1, int(timeout_seconds)),
            tool=tool,
            **({"report_outcomes": True} if report_outcomes else {}),
        )
    ended_at = datetime.now(UTC).isoformat()
    if str(outcome.reason or "").startswith("late_result:"):
        # P46D-04: no candidate finding. The stale completion ends here,
        # without repair, failure or publication writes.
        raise SandboxLateResult(str(outcome.reason))
    if not outcome.accepted or outcome.result is None:
        raise OSError(f"sandbox_gateway_refused:{outcome.reason}")
    result = outcome.result
    output = contained_output(result)
    if result.execution_status not in {"SUCCESS", "EXECUTION_FAILED", "TIMEOUT"}:
        raise OSError(f"sandbox_gateway_refused:{result.execution_status.lower()}")
    from app.services.orchestration.execution.execution_flow import (
        contained_verification_evidence,
    )

    _retain_candidate_run(
        context,
        contained_verification_evidence(
            command or shlex.join(["python", "-m", tool, *args]),
            result,
            started_at=started_at,
            ended_at=ended_at,
            output=output,
        ),
    )
    return (None if result.execution_status == "TIMEOUT" else result.exit_code), output


@dataclass(frozen=True)
class SandboxGatewayOutcome:
    accepted: bool
    reason: str | None = None
    result: ExecutionResult | None = None
    authorization: dict[str, Any] | None = None

    @property
    def execution_kind(self) -> str:
        """What is known about the Sandbox process, accepted result or not."""

        status = self.result.execution_status if self.result else None
        if status in {"SUCCESS", "EXECUTION_FAILED", "TIMEOUT"}:
            return "host_sandbox"
        if self.authorization is None or status == "REJECTED":
            return "not_started"  # never submitted, or refused by the Launcher
        # Submitted, but the reply was lost, invalid or inconclusive.
        return "unknown"


class SandboxAuthorityError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def sandboxable_python_script(command: str) -> str | None:
    """Return the script only for the admitted self-contained form."""

    from app.services.orchestration.phases.execution_local_steps import (
        _is_literal_sys_exit_script,
    )

    try:
        tokens = shlex.split(" ".join(str(command or "").split()), posix=True)
    except ValueError:
        return None
    if len(tokens) != 3 or tokens[0] not in {"python", "python3"} or tokens[1] != "-c":
        return None
    return tokens[2] if _is_literal_sys_exit_script(tokens[2]) else None


_PYTHON_EXECUTABLES = frozenset({"python", "python3"})
_VENV_PYTHONS = frozenset(
    {".venv/bin/python", ".venv/bin/python3", "venv/bin/python", "venv/bin/python3"}
)


_PYTEST_NAME_FILTER = re.compile(r""" -k[ =]?(?:"[\w ]+"|'[\w ]+'|\w+)(?= |$)""")


def sandbox_pytest_arguments(command: str, project_dir: Path) -> list[str] | None:
    """Pytest arguments for an admitted pytest command, else None.

    Reuses the existing acceptance-command grammar (``_admit_pytest_command``:
    no shell metacharacters, allowlisted flags, workspace-relative paths). The
    interpreter token is not executed: the Sandbox image provides Python, so
    an absolute or project-venv interpreter is normalized to ``python``. A
    ``-k`` filter is dropped: the named files are checked completely, which
    is never less than what the command asked for.
    """

    from app.services.orchestration.validation.candidate_checks import (
        _admit_pytest_command,
    )

    text = _PYTEST_NAME_FILTER.sub("", " ".join(str(command or "").split()))
    tokens = text.split(" ")
    if tokens and (Path(tokens[0]).is_absolute() or tokens[0] in _VENV_PYTHONS):
        if Path(tokens[0]).name.startswith("python"):
            tokens[0] = "python"
    if not tokens or not (
        tokens[0] == "pytest"
        or (tokens[0] in _PYTHON_EXECUTABLES and tokens[1:3] == ["-m", "pytest"])
    ):
        return None
    admitted, _reason = _admit_pytest_command(" ".join(tokens), project_dir)
    if admitted is None:
        return None
    return list(admitted.pytest_args) or None


def sandbox_compileall_paths(command: str, project_dir: Path) -> list[str] | None:
    """Paths for the Orchestrator-built ``<python> -m compileall -q <paths>``.

    Only that exact candidate-validation shape: existing workspace-relative
    ``.py`` files, no options other than ``-q``.
    """

    tokens = " ".join(str(command or "").split()).split(" ")
    if not tokens or not Path(tokens[0]).name.startswith("python"):
        return None
    if tokens[1:4] != ["-m", "compileall", "-q"] or len(tokens) < 5:
        return None
    root = Path(project_dir).resolve()
    paths = []
    for raw in tokens[4:]:
        try:
            validate_snapshot_path(raw)
        except RequestRejected:
            return None
        candidate = (root / raw).resolve()
        if not raw.endswith(".py") or root not in candidate.parents:
            return None
        if not candidate.is_file():
            return None
        paths.append(raw)
    return paths


class SandboxSnapshotRejected(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# Regenerable caches only; excluded content can never be read by a test.
_SNAPSHOT_SKIPPED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache"})
_SNAPSHOT_CREDENTIAL_NAMES = frozenset(
    {".env", ".netrc", ".pypirc", ".npmrc", "credentials.json"}
)
_SNAPSHOT_CREDENTIAL_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _credential_like(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered in _SNAPSHOT_CREDENTIAL_NAMES
        or lowered.startswith((".env.", "id_rsa", "id_ed25519", "id_ecdsa"))
        or lowered.endswith(_SNAPSHOT_CREDENTIAL_SUFFIXES)
    )


def _environment_template(name: str) -> bool:
    """A committed list of setting names, such as ``.env.example``."""

    lowered = name.lower()
    return lowered.startswith(".env.") and lowered.endswith(
        (".example", ".sample", ".template", ".dist")
    )


# Room kept for the project's installed packages when files are left out.
_OMITTING_SHARE = 0.75


def _always_sent(path: str) -> bool:
    return path.endswith((".py", ".pyi")) or (
        path.rpartition("/")[2] in PYTEST_CONFIG_FILES
    )


def _client_from_environment() -> SandboxClient:
    from app.services.sandbox_bridge.host_service import load_key

    socket_path = os.environ.get("SANDBOX_BRIDGE_SOCKET", "").strip()
    key_file = os.environ.get("SANDBOX_BRIDGE_KEY_FILE", "").strip()
    if not socket_path or not key_file:
        raise SandboxAuthorityError("sandbox_bridge_unconfigured")
    try:
        key = load_key(Path(key_file))
    except Exception:
        raise SandboxAuthorityError("sandbox_bridge_key_unavailable") from None
    return SandboxClient(socket_path, key)


_CAPACITY: dict[str, SnapshotCapacity] = {}


def snapshot_capacity() -> SnapshotCapacity:
    """What the running Launcher accepts, asked once per process and Launcher.

    The application restarts with a replaced Launcher. Until one answers, the
    limits that every version accepts apply.
    """

    socket_path = os.environ.get("SANDBOX_BRIDGE_SOCKET", "").strip()
    if socket_path not in _CAPACITY:
        try:
            _CAPACITY[socket_path] = _client_from_environment().snapshot_capacity()
        except (SandboxAuthorityError, OSError):
            return PREVIOUS_CAPACITY
    return _CAPACITY[socket_path]


def _within_limits(sizes: dict[str, int]) -> set[str]:
    """The files to send of a project that may exceed the snapshot limits.

    Python and pytest configuration always travel. When not everything fits,
    data beside code is preferred to other files and small files to large ones.
    """

    capacity = snapshot_capacity()
    admitted = dict(sizes)
    for path, size in sizes.items():
        if size > capacity.file_bytes:
            if _always_sent(path):
                raise SandboxSnapshotRejected("snapshot_file_too_large")
            del admitted[path]
    if len(admitted) <= MAX_SNAPSHOT_FILES and (
        sum(admitted.values()) <= capacity.total_bytes
    ):
        return set(admitted)
    sent = {path for path in admitted if _always_sent(path)}
    total = sum(admitted[path] for path in sent)
    if len(sent) > MAX_SNAPSHOT_FILES:
        raise SandboxSnapshotRejected("snapshot_file_count_exceeded")
    if total > capacity.total_bytes:
        raise SandboxSnapshotRejected("snapshot_too_large")
    code = {path.partition("/")[0] for path in sent if "/" in path}
    for path in sorted(
        admitted.keys() - sent,
        key=lambda item: (item.partition("/")[0] not in code, admitted[item], item),
    ):
        if (
            len(sent) < MAX_SNAPSHOT_FILES * _OMITTING_SHARE
            and total + admitted[path] <= capacity.total_bytes * _OMITTING_SHARE
        ):
            sent.add(path)
            total += admitted[path]
    return sent


def _snapshot_files(
    root: Path,
    *,
    task_sandbox_root: bool,
    only: Callable[[str], bool] | None = None,
) -> tuple[dict[str, tuple[Path, os.stat_result]], list[str]]:
    """Files to send by path, and the project files that are left out."""

    from app.services.workspace.control_state_paths import CONTROL_STATE_DIR_NAME
    from app.services.workspace.workspace_paths import RUNTIME_METADATA_FILENAME

    found: dict[str, tuple[Path, os.stat_result]] = {}
    withheld: list[str] = []

    def linked_file(link: Path) -> Path:
        try:
            target = link.resolve()
        except (OSError, RuntimeError):
            raise SandboxSnapshotRejected("snapshot_symlink_rejected") from None
        inside = target.is_relative_to(root) and target.relative_to(root).parts
        if (
            not inside
            or inside[0] == CONTROL_STATE_DIR_NAME
            or _SNAPSHOT_SKIPPED_DIRS & set(inside)
            or _credential_like(target.name)
            or not target.is_file()
        ):
            raise SandboxSnapshotRejected("snapshot_symlink_rejected")
        return target

    def walk(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as iterator:
            children = sorted(iterator, key=lambda entry: entry.name)
        for child in children:
            rel = f"{prefix}{child.name}"
            st = child.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                if child.name in _SNAPSHOT_SKIPPED_DIRS or (
                    not prefix and child.name == CONTROL_STATE_DIR_NAME
                ):
                    continue
                walk(directory / child.name, rel + "/")
                continue
            if child.name.endswith((".pyc", ".pyo")):
                continue
            source = directory / child.name
            if stat.S_ISLNK(st.st_mode):
                source = linked_file(source)
                st = source.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise SandboxSnapshotRejected("snapshot_special_file_rejected")
            if task_sandbox_root and rel == RUNTIME_METADATA_FILENAME:
                continue
            if _credential_like(child.name):
                withheld.append(rel)
                continue
            try:
                validate_snapshot_path(rel)
            except RequestRejected:
                raise SandboxSnapshotRejected("snapshot_path_invalid") from None
            found[rel] = (source, st)

    try:
        walk(root, "")
    except OSError:
        raise SandboxSnapshotRejected("snapshot_read_failed") from None
    if only is not None:
        found = {path: item for path, item in found.items() if only(path)}
    sent = _within_limits({path: st.st_size for path, (_source, st) in found.items()})
    if only is not None and len(sent) < len(found):
        # Chosen because the run reads them: without one its result is wrong.
        raise SandboxSnapshotRejected("snapshot_too_large")
    return (
        {path: found[path] for path in sorted(sent)},
        sorted([*withheld, *(found.keys() - sent)]),
    )


def unsent_project_files(project_dir: Path) -> list[str]:
    """Project files a contained run does not see, for the reviewer.

    Environment templates are left out of the list: they hold no test data.
    """

    try:
        _sent, unsent = _snapshot_files(Path(project_dir), task_sandbox_root=False)
    except SandboxSnapshotRejected:
        return []
    return [path for path in unsent if not _environment_template(Path(path).name)]


def build_workspace_snapshot(
    project_dir: Path,
    *,
    task_sandbox_root: bool = False,
    only: Callable[[str], bool] | None = None,
) -> tuple[list[dict[str, object]], str]:
    """Read the Task workspace into the bounded v3 wire snapshot.

    Fails closed on special or multiply-linked files, unsafe paths and Python
    files over any bound. Credential-like files are never read or sent, and
    other files that do not fit are left out (``unsent_project_files``). A
    symlink to a regular file of the same workspace is sent as that file's
    content; every other symlink fails closed. The returned digest is
    computed from exactly the bytes sent.

    P43-PRODUCT-23B: Orchestrator-owned metadata at the root is not sent. The
    root ``.agent`` directory is control state (hydration never copies a
    project's own, Path Authority rejects declarations naming it). The root
    ``runtime.json`` is skipped only when ``task_sandbox_root`` says the root
    is this attempt's Task Sandbox, whose allocator writes it there (hydration
    never copies a project's own). Neither skip applies below the root.

    ``only`` selects the files that a run reads. Then none may be left out.
    """

    root = Path(project_dir)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise SandboxSnapshotRejected("snapshot_root_invalid")
    if root.resolve() != root:
        raise SandboxSnapshotRejected("snapshot_root_not_canonical")
    files, _unsent = _snapshot_files(
        root, task_sandbox_root=task_sandbox_root, only=only
    )
    entries: list[dict[str, object]] = []
    for rel, (source, st) in files.items():
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino, opened.st_size) != (
                    st.st_dev,
                    st.st_ino,
                    st.st_size,
                ):
                    raise SandboxSnapshotRejected("snapshot_changed_during_read")
                data = b""
                while part := os.read(fd, st.st_size + 1 - len(data)):
                    data += part
            finally:
                os.close(fd)
        except OSError:
            raise SandboxSnapshotRejected("snapshot_read_failed") from None
        if len(data) != st.st_size:
            raise SandboxSnapshotRejected("snapshot_changed_during_read")
        entries.append(
            {
                "path": rel,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "content": base64.b64encode(data).decode("ascii"),
            }
        )
    if not entries:
        raise SandboxSnapshotRejected("snapshot_empty")
    try:
        _files, digest = decode_workspace_snapshot(entries)
    except RequestRejected as exc:
        raise SandboxSnapshotRejected(str(exc)) from None
    return entries, digest


# The packages of the pytest image (scripts/sandbox/pytest-image). pytest has
# already imported them when a project's source directory joins the path.
_SANDBOX_IMAGE_MODULES = frozenset(
    {"_pytest", "iniconfig", "packaging", "pluggy", "py", "pygments", "pytest"}
)
PYTEST_CONFIG_FILES = frozenset(
    {
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "pyproject.toml",
        "tox.ini",
        "setup.cfg",
    }
)
_SRC_LAYOUT_OPTION = "--override-ini=pythonpath=src"


def src_layout_pytest_arguments(
    snapshot: list[dict[str, object]], pytest_args: list[str]
) -> list[str]:
    """P47-PORTABILITY-02: the fixed pytest option for a ``src/`` layout, or none.

    Decided only from the snapshot about to run, so the baseline, every step
    and the candidate follow one rule. A project with its own ``pythonpath``
    keeps it, with ``src`` last: its tests find the package because the project
    is installed. Nothing in the option comes from the model. It is left out
    when that setting cannot be read or already has ``src``, when a nested
    pytest configuration would change what ``src`` is relative to, and when a
    ``src/`` name is also a root or standard-library name.

    Raises ``SandboxSnapshotRejected`` when a ``src/`` package has the name of
    an image package: the tests would import the image's copy, and their result
    would say nothing about the project.
    """

    paths = {str(entry["path"]): entry for entry in snapshot}

    def top_level(prefix: str) -> set[str]:
        names = set()
        for path in paths:
            if path.startswith(prefix) and path.endswith(".py"):
                name = path[len(prefix) :].partition("/")[0].removesuffix(".py")
                if name.isidentifier():
                    names.add(name)
        return names

    if "src/__init__.py" in paths:
        return []
    source_names = top_level("src/")
    if not source_names:
        return []
    root_names = top_level("")
    if (source_names & _SANDBOX_IMAGE_MODULES) - root_names:
        raise SandboxSnapshotRejected("snapshot_shadowed_by_sandbox_image")
    if source_names & (root_names | sys.stdlib_module_names):
        return []
    configured = configured_test_path(snapshot)
    if configured is None or "src" in map(os.path.normpath, configured):
        return []
    for argument in pytest_args:
        if argument.startswith("-"):
            continue
        parts = argument.partition("::")[0].rstrip("/").split("/")
        for depth in range(1, len(parts) + 1):
            directory = "/".join(parts[:depth])
            if any(f"{directory}/{name}" in paths for name in PYTEST_CONFIG_FILES):
                return []
    if len(pytest_args) >= MAX_PYTEST_ARGS:
        return []
    if configured:
        path = shlex.join([*configured, "src"])
        return [f"--override-ini=pythonpath={path}"]
    return [_SRC_LAYOUT_OPTION]


def _dependency_admitted(path: str, data: bytes) -> bool:
    # A list of public certificates, which HTTP clients load, is no credential.
    certificates = (
        path.endswith(".pem")
        and b"BEGIN CERTIFICATE" in data
        and b"PRIVATE KEY" not in data
    )
    if _credential_like(path.rpartition("/")[2]) and not certificates:
        return False
    try:
        validate_snapshot_path(path)
    except RequestRejected:
        return False
    return True


def dependency_rules() -> SnapshotRules:
    capacity = snapshot_capacity()
    return SnapshotRules(
        MAX_SNAPSHOT_FILES,
        capacity.total_bytes,
        capacity.file_bytes,
        _dependency_admitted,
    )


def _with_project_dependencies(
    context: SandboxExecutionContext,
    snapshot: list[dict[str, object]],
    digest: str,
    *,
    src_layout: bool,
    pytest_args: Sequence[str] = (),
) -> tuple[list[dict[str, object]], str, list[str]]:
    """Add the project's installed environment, when it has and needs one."""

    entries, options, unread = project_environment(
        snapshot,
        _project_root(context),
        dependency_rules(),
        image_modules=_SANDBOX_IMAGE_MODULES,
        src_layout=src_layout,
        targets=pytest_args,
    )
    if not entries:
        return snapshot, digest, []
    if unread:
        logger.info(
            "[C2_SANDBOX] %d documentation or lock files make room for packages",
            len(unread),
        )
    kept = [entry for entry in snapshot if entry["path"] not in unread]
    combined = sorted([*kept, *entries], key=lambda entry: str(entry["path"]))
    try:
        _files, combined_digest = decode_workspace_snapshot(combined)
    except RequestRejected:
        return snapshot, digest, []
    return combined, combined_digest, options


_OUTCOME_PLUGIN = "sandbox_outcome_report"
# Where the Launcher's type check program expects the installed packages.
TYPE_PACKAGES = f"{DEPENDENCY_DIR}/types.gz"
# The complete run without what is only for a person to read.
_OUTCOME_OPTIONS = ("-q", "--tb=no", "--disable-warnings", "--maxfail=0")


def _with_outcome_report(
    snapshot: list[dict[str, object]], digest: str
) -> tuple[list[dict[str, object]], str, list[str]]:
    """Add the plugin that reports each outcome.

    Without it, for example beside a project at the snapshot limit, the run has
    no report and nothing is concluded from it.
    """

    options = list(_OUTCOME_OPTIONS)
    data = Path(__file__).with_name(f"{_OUTCOME_PLUGIN}.py").read_bytes()
    try:
        combined, combined_digest = _with_file(snapshot, f"{_OUTCOME_PLUGIN}.py", data)
    except RequestRejected:
        return snapshot, digest, options
    return combined, combined_digest, [*options, "-p", _OUTCOME_PLUGIN]


def _with_file(
    snapshot: list[dict[str, object]], path: str, data: bytes
) -> tuple[list[dict[str, object]], str]:
    """The snapshot and its digest with one more file, within the same limits."""

    entry = {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content": base64.b64encode(data).decode("ascii"),
    }
    combined = sorted([*snapshot, entry], key=lambda item: str(item["path"]))
    return combined, decode_workspace_snapshot(combined)[1]


def _project_root(context: SandboxExecutionContext) -> Path | None:
    from app.models import Project, Task
    from app.services.workspace.project_isolation_service import (
        resolve_project_workspace_path,
    )

    project = (
        context.db.query(Project.workspace_path, Project.name)
        .join(Task, Task.project_id == Project.id)
        .filter(Task.id == context.task_id)
        .first()
    )
    if project is None:
        return None
    return resolve_project_workspace_path(
        project.workspace_path, project.name, db=context.db
    )


def explain_unavailable_modules(
    context: SandboxExecutionContext, names: list[str]
) -> str:
    """For the operator: why each module or option is missing in the Sandbox."""

    root = _project_root(context)
    return "; ".join(
        f"{name}: {unavailable_dependency(root, name, dependency_rules())}"
        for name in names[:5]
    )


def _current_worker_identity() -> tuple[int, str, str | None]:
    from app.services.execution.process_identity import (
        current_process_start_identity,
    )

    pid = os.getpid()
    return pid, socket.gethostname(), current_process_start_identity(pid)


def _holds_writer_lock(db: Any) -> bool:
    """Whether this session has an uncommitted write; True when unknown.

    The SQLite driver opens a transaction only before a write, so an open one
    holds the database's single writer lock.
    """

    try:
        held = db.connection().connection.dbapi_connection.in_transaction
    except Exception:
        return True
    return held is not False


def resolve_attempt_authority(context: SandboxExecutionContext) -> dict[str, Any]:
    """Read the live attempt and verify this Worker owns its current claim."""

    from app.models import Session as SessionModel, Task, TaskExecution, TaskStatus
    from sqlalchemy import func

    db = context.db
    # Column queries read committed state without touching the identity map.
    row = (
        db.query(
            TaskExecution.session_id,
            TaskExecution.task_id,
            TaskExecution.attempt_number,
            TaskExecution.status,
            TaskExecution.dispatch_state,
            TaskExecution.dispatch_session_instance_id,
            TaskExecution.dispatch_celery_task_id,
            TaskExecution.dispatch_lease_fence,
            TaskExecution.worker_pid,
            TaskExecution.worker_hostname,
            TaskExecution.worker_process_start_identity,
        )
        .filter(TaskExecution.id == context.task_execution_id)
        .first()
    )
    if row is None:
        raise SandboxAuthorityError("task_execution_missing")
    if (row.session_id, row.task_id) != (context.session_id, context.task_id):
        raise SandboxAuthorityError("task_execution_binding_mismatch")
    if row.status == TaskStatus.CANCELLED:
        raise SandboxAuthorityError("task_execution_cancelled")
    if row.status != TaskStatus.RUNNING:
        raise SandboxAuthorityError("task_execution_not_running")
    if row.dispatch_state != "CLAIMED" or not row.dispatch_celery_task_id:
        raise SandboxAuthorityError("dispatch_not_claimed")
    if (
        not context.session_instance_id
        or row.dispatch_session_instance_id != context.session_instance_id
    ):
        raise SandboxAuthorityError("session_generation_mismatch")
    latest = (
        db.query(func.max(TaskExecution.attempt_number))
        .filter(
            TaskExecution.session_id == row.session_id,
            TaskExecution.task_id == row.task_id,
        )
        .scalar()
    )
    if latest != row.attempt_number:
        raise SandboxAuthorityError("stale_attempt")
    pid, hostname, start_identity = _current_worker_identity()
    if (
        row.worker_pid != pid
        or row.worker_hostname != hostname
        or not start_identity
        or row.worker_process_start_identity != start_identity
    ):
        raise SandboxAuthorityError("worker_ownership_mismatch")
    session = (
        db.query(
            SessionModel.status,
            SessionModel.is_active,
            SessionModel.instance_id,
            SessionModel.deleted_at,
        )
        .filter(SessionModel.id == row.session_id)
        .first()
    )
    if (
        session is None
        or session.status != "running"
        or not session.is_active
        or session.deleted_at is not None
    ):
        raise SandboxAuthorityError("session_not_running")
    if session.instance_id != context.session_instance_id:
        raise SandboxAuthorityError("session_generation_mismatch")
    task_status = db.query(Task.status).filter(Task.id == row.task_id).scalar()
    if task_status != TaskStatus.RUNNING:
        # The Task row is the existing cancellation authority.
        raise SandboxAuthorityError("task_not_running")
    return {
        "task_execution_id": context.task_execution_id,
        "session_id": row.session_id,
        "session_instance_id": context.session_instance_id,
        "task_id": row.task_id,
        "attempt_number": row.attempt_number,
        "worker_identity": f"{hostname}:{pid}:{start_identity}",
        "dispatch_fence": int(row.dispatch_lease_fence or 0),
        "dispatch_celery_task_id": row.dispatch_celery_task_id,
    }


def _run_seconds_cap(locked: bool) -> int:
    return (
        C2_SANDBOX_TIMEOUT_CAP_SECONDS
        if locked
        else C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS
    )


def _run_seconds(context: SandboxExecutionContext, timeout_seconds: int) -> int:
    """How long a run asked for ``timeout_seconds`` is given."""

    cap = _run_seconds_cap(_holds_writer_lock(context.db))
    return max(1, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS, cap))


def _is_task_sandbox(context: SandboxExecutionContext, root: Path) -> bool:
    """The allocator's layout: RUNTIME_ROOT/tasks/<project>/<task execution>."""

    from app.services.workspace.system_settings import get_effective_runtime_root

    return root.name == str(context.task_execution_id) and (
        root.parent.parent == get_effective_runtime_root(context.db) / "tasks"
    )


class SandboxExecutionGateway:
    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time):
        self.client, self.clock = client, clock

    @classmethod
    def from_environment(cls) -> "SandboxExecutionGateway":
        return cls(_client_from_environment())

    def execute_python(
        self, context: SandboxExecutionContext, script: str, timeout_seconds: int
    ) -> SandboxGatewayOutcome:
        return self._execute(context, PROFILE, script, timeout_seconds)

    def execute_pytest(
        self,
        context: SandboxExecutionContext,
        pytest_args: list[str],
        project_dir: Path,
        timeout_seconds: int,
        *,
        tool: str = "pytest",
        report_outcomes: bool = False,
    ) -> SandboxGatewayOutcome:
        """Run admitted pytest arguments over the current Task workspace.

        Attempt authority is verified first; the snapshot is then read from
        the trusted lifecycle's workspace path and bound by digest. The
        Sandbox result never writes back to the workspace.
        """

        try:
            resolve_attempt_authority(context)
        except SandboxAuthorityError as exc:
            return SandboxGatewayOutcome(False, exc.reason)
        root = Path(project_dir)
        try:
            snapshot, digest = build_workspace_snapshot(
                root, task_sandbox_root=_is_task_sandbox(context, root)
            )
            arguments = list(pytest_args)
            if tool == "pytest":
                source_option = src_layout_pytest_arguments(snapshot, arguments)
                snapshot, digest, dependency_option = _with_project_dependencies(
                    context,
                    snapshot,
                    digest,
                    src_layout=bool(source_option),
                    pytest_args=arguments,
                )
                added = len(source_option) + len(dependency_option)
                if len(arguments) + added <= MAX_PYTEST_ARGS:
                    arguments = dependency_option + arguments
                if report_outcomes:
                    snapshot, digest, options = _with_outcome_report(snapshot, digest)
                    if len(arguments) + len(options) + len(source_option) <= (
                        MAX_PYTEST_ARGS
                    ):
                        arguments = options + arguments
                arguments = source_option + arguments
                if len(arguments) < MAX_PYTEST_ARGS:
                    arguments = arguments + runner_option_override(snapshot)
                if len(arguments) < MAX_PYTEST_ARGS:
                    # Names the test that hangs before the run is stopped.
                    report_after = max(1, _run_seconds(context, timeout_seconds) // 2)
                    arguments = arguments + [
                        f"--override-ini={_HANG_REPORT_OPTION}={report_after}"
                    ]
        except SandboxSnapshotRejected as exc:
            return SandboxGatewayOutcome(False, exc.reason)

        def run(selected: list[str]) -> SandboxGatewayOutcome:
            return self._execute(
                context,
                PYTEST_PROFILE,
                encode_tool_invocation(tool, selected),
                timeout_seconds,
                snapshot=snapshot,
                snapshot_sha256=digest,
            )

        outcome = run(arguments)
        if _hang_report_failed(outcome.result):
            # A project's test left no thread for it. That run ended because of
            # this option, not because of the project.
            logger.info("[C2_SANDBOX] no thread for the hang report; run without it")
            outcome = run([arg for arg in arguments if _HANG_REPORT_OPTION not in arg])
        return outcome

    def execute_type_check(
        self,
        context: SandboxExecutionContext,
        args: list[str],
        project_dir: Path,
        timeout_seconds: int,
        *,
        packages: bytes,
        only: Callable[[str], bool] | None,
    ) -> SandboxGatewayOutcome:
        """Check the types of the current Task workspace (P52-VERIFY-27).

        ``packages`` is the archive of the project's installed compiler and
        declaration files; it travels inside the same digest-bound snapshot.
        """

        try:
            resolve_attempt_authority(context)
        except SandboxAuthorityError as exc:
            return SandboxGatewayOutcome(False, exc.reason)
        try:
            if TYPE_CHECK_PROFILE not in self.client.profiles():
                return SandboxGatewayOutcome(False, "launcher_without_type_check")
        except (OSError, TimeoutError):
            return SandboxGatewayOutcome(False, "launcher_unreachable")
        root = Path(project_dir)
        try:
            snapshot, _digest = build_workspace_snapshot(
                root, task_sandbox_root=_is_task_sandbox(context, root), only=only
            )
            snapshot, digest = _with_file(snapshot, TYPE_PACKAGES, packages)
        except (SandboxSnapshotRejected, RequestRejected) as exc:
            return SandboxGatewayOutcome(False, str(exc))
        return self._execute(
            context,
            TYPE_CHECK_PROFILE,
            encode_tool_invocation("tsc", args),
            timeout_seconds,
            snapshot=snapshot,
            snapshot_sha256=digest,
        )

    def _execute(
        self,
        context: SandboxExecutionContext,
        profile: str,
        code: str,
        timeout_seconds: int,
        *,
        snapshot: list[dict[str, object]] | None = None,
        snapshot_sha256: str | None = None,
    ) -> SandboxGatewayOutcome:
        locked = _holds_writer_lock(context.db)
        cap = _run_seconds_cap(locked)
        timeout = _run_seconds(context, timeout_seconds)
        # The Launcher runs one check at a time and refuses another attempt's
        # meanwhile. Wait for that run, but never while holding the lock.
        give_up_at = time.monotonic() + (0 if locked else cap)
        while True:
            if context.deadline_at is not None:
                # Read again for each submission: waiting has used some of it.
                left = context.deadline_at.timestamp() - self.clock()
                timeout = min(timeout, int(left) - _STOP_GRACE_SECONDS)
                if timeout < 1:
                    return SandboxGatewayOutcome(False, "attempt_deadline_reached")
            outcome = self._submit(
                context, profile, code, timeout, snapshot, snapshot_sha256
            )
            if (
                outcome.reason != "host_rejected:launcher_busy"
                or time.monotonic() >= give_up_at
            ):
                return outcome
            time.sleep(_BUSY_POLL_SECONDS)

    def _submit(
        self,
        context: SandboxExecutionContext,
        profile: str,
        code: str,
        timeout: int,
        snapshot: list[dict[str, object]] | None,
        snapshot_sha256: str | None,
    ) -> SandboxGatewayOutcome:
        try:
            authority = resolve_attempt_authority(context)
        except SandboxAuthorityError as exc:
            return SandboxGatewayOutcome(False, exc.reason)
        try:
            launcher_epoch = self.client.launcher_epoch()
        except RequestRejected as exc:
            return SandboxGatewayOutcome(False, f"host_rejected:{exc}")
        except (OSError, TimeoutError):
            return SandboxGatewayOutcome(False, "host_unavailable")
        issued_at = int(self.clock())
        request_id = str(uuid.uuid4())
        authorization = {
            "version": AUTHORIZATION_VERSION,
            **authority,
            "operation_sha256": operation_sha256(
                execution_profile=profile,
                code=code,
                timeout_seconds=timeout,
                snapshot_sha256=snapshot_sha256,
            ),
            "input_sha256": input_sha256(code, snapshot_sha256),
            "nonce": request_id,
            "issued_at": issued_at,
            "expires_at": issued_at + AUTHORIZATION_TTL_SECONDS,
            # Read over the authenticated socket just before binding; a
            # restarted Launcher has a new epoch and refuses this binding.
            "launcher_epoch": launcher_epoch,
        }
        request = ExecutionRequest(
            request_id,
            str(authority["task_id"]),
            execution_ref(authority["task_execution_id"], authority["attempt_number"]),
            str(uuid.uuid4()),
            profile,
            code,
            timeout,
            issued_at,
            secrets.token_hex(32),
            version=3 if snapshot is not None else 2,
            authorization=authorization,
            workspace_snapshot=snapshot,
        )
        # Stop ends this process with SIGTERM; the run must not outlive it.
        finished = register_forced_termination_cleanup(
            lambda: self.client.cancel(request_id, request.cancellation_token)
        )
        try:
            result = self.client.execute(request)
        except RequestNotSubmitted as exc:
            return SandboxGatewayOutcome(False, f"request_not_submitted:{exc}")
        except RequestRejected as exc:
            return SandboxGatewayOutcome(
                False, f"bridge_result_invalid:{exc}", authorization=authorization
            )
        finally:
            finished()
        # Identifiers only: correlates this attempt with the Launcher journal
        # and ledger, which record the request ID but not the binding.
        logger.info(
            "[C2_SANDBOX] request=%s task_execution_id=%s attempt=%s session_id=%s"
            " dispatch_fence=%s celery_task_id=%s launcher_epoch=%s status=%s exit=%s",
            request_id,
            authority["task_execution_id"],
            authority["attempt_number"],
            authority["session_id"],
            authority["dispatch_fence"],
            authority["dispatch_celery_task_id"],
            launcher_epoch,
            result.execution_status,
            result.exit_code,
        )
        if result.execution_status == "REJECTED":
            return SandboxGatewayOutcome(
                False,
                f"host_rejected:{result.error_code}",
                result,
                authorization,
            )
        if result.execution_status == "UNAVAILABLE":
            return SandboxGatewayOutcome(
                False, "host_unavailable", result, authorization
            )
        try:
            after = resolve_attempt_authority(context)
        except SandboxAuthorityError as exc:
            return SandboxGatewayOutcome(
                False, f"late_result:{exc.reason}", result, authorization
            )
        if after != authority:
            return SandboxGatewayOutcome(
                False, "late_result:dispatch_fence_changed", result, authorization
            )
        return SandboxGatewayOutcome(True, None, result, authorization)


def generated_code_execution_unavailable_reason() -> str | None:
    """P48-ARCH-02: why generated code cannot run here, when already known.

    Configuration only: no Launcher request is made. ``None`` means a route is
    selected and configured, not that a later execution will succeed; the
    execution route still enforces containment and types any later failure.
    """

    if local_workspace_execution_admitted():
        return None
    if not sandbox_c2_mode_enabled():
        return LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE
    try:
        SandboxExecutionGateway.from_environment()
    except SandboxAuthorityError as exc:
        return exc.reason
    return None


def refuse_without_generated_code_execution(
    execution_profile: str, *, emit_live: Callable[..., Any]
) -> None:
    """P48-ARCH-02: refuse before Discovery or Planning sends a request.

    A Task whose profile needs generated-code execution is refused when this
    deployment is already known to lack a contained route. ``review_only`` is
    the inspection-only profile and needs none. The refusal is the existing
    typed containment terminal (no retry, recovery or repair); the execution
    route still enforces containment on its own.
    """

    if execution_profile == "review_only":
        return
    reason = generated_code_execution_unavailable_reason()
    if reason is None:
        return
    emit_live(
        "ERROR",
        "[ORCHESTRATION] Task refused before Planning: this deployment cannot "
        f"run generated code ({reason})",
        metadata={
            "event_type": "execution_capability_refused",
            "phase": "admission",
            "reason": reason,
            "execution_profile": execution_profile,
        },
    )
    raise SandboxLocalExecutionRefused(
        f"generated_code_execution_unavailable:{reason}:"
        f"execution_profile={execution_profile}"
    )


__all__ = [
    "explain_unavailable_modules",
    "generated_code_execution_unavailable_reason",
    "bound_sandbox_execution_context",
    "current_sandbox_execution_context",
    "execute_candidate_command_in_sandbox",
    "contained_output",
    "run_contained_tool",
    "c2_structured_file_ops_authority_check",
    "SandboxSnapshotRejected",
    "build_workspace_snapshot",
    "unsent_project_files",
    "sandbox_compileall_paths",
    "sandbox_pytest_arguments",
    "src_layout_pytest_arguments",
    "C2_BRIDGE_MODE",
    "C2_SANDBOX_TIMEOUT_CAP_SECONDS",
    "SandboxAuthorityError",
    "SandboxExecutionContext",
    "SandboxExecutionGateway",
    "SandboxGatewayOutcome",
    "SandboxLocalExecutionRefused",
    "LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE",
    "local_workspace_execution_admitted",
    "require_protected_provider_execution",
    "refuse_local_execution",
    "trusted_local_workspace_execution",
    "resolve_attempt_authority",
    "sandbox_c2_mode_enabled",
    "sandboxable_python_script",
]
