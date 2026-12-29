"""How many requests one model server gets at once, over all processes.

Every request that this application sends to a model server takes one of the
server's places. The places are lock files, so the kernel frees them when a
process ends. ``PLANNING_MAX_PARALLEL_REQUESTS`` declares how many there are.

Only processes that use the same files count together: those of one account on
one machine. Another account, container or machine has places of its own.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
import errno
from functools import wraps
import hashlib
import logging
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional
from urllib.parse import urlsplit

from app.config import settings
from app.services.workspace.file_lock import fcntl

_logger = logging.getLogger(__name__)

# Private: another account that can open a lock file can also hold its lock.
_PRIVATE_DIRECTORY = (
    Path(tempfile.gettempdir()) / f"orchestrator-request-places-{os.getuid()}"
)
OPENCLAW_PLANNING_LOCK_PATH = Path(
    os.environ.get(
        "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK",
        str(_PRIVATE_DIRECTORY / "orchestrator-openclaw-planning.lock"),
    )
)
# Another Task's request may use its whole timeout. Giving up earlier would fail
# this Task, or cost it its better prompt, for merely waiting. The limit starts
# again whenever another request gets its turn.
OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS = float(
    os.environ.get(
        "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS",
        str(max(300, settings.PLANNING_DIRECT_TIMEOUT_SECONDS)),
    )
)
OPENCLAW_PLANNING_LOCK_POLL_SECONDS = float(
    os.environ.get("ORCHESTRATOR_OPENCLAW_PLANNING_LOCK_POLL_SECONDS", "0.05")
)
# Names of this machine; they must not count as different model servers.
_LOCAL_HOST_NAMES = frozenset(
    {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}
)
# Servers whose place the current request already has through its caller.
_held_servers: ContextVar[FrozenSet[str]] = ContextVar(
    "held_model_servers", default=frozenset()
)


def _server(base_url: Any) -> str:
    try:
        host = urlsplit(str(base_url or "")).hostname or ""
    except ValueError:
        host = ""
    return "localhost" if host in _LOCAL_HOST_NAMES else host


def _paths(server: str) -> List[Path]:
    """One lock file per request that the server may have at once.

    The OpenClaw CLI has one session store per machine. It, and a runtime whose
    server is not known, use the one shared file.
    """
    shared = OPENCLAW_PLANNING_LOCK_PATH
    if not server:
        return [shared]
    name = hashlib.sha256(server.encode("utf-8")).hexdigest()[:12]
    return [
        shared.with_name(f"{shared.stem}-{name}-{number}{shared.suffix}")
        for number in range(settings.PLANNING_MAX_PARALLEL_REQUESTS)
    ]


def _ensure_directory(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory != _PRIVATE_DIRECTORY:
        return
    found = os.lstat(directory)
    if (
        not stat.S_ISDIR(found.st_mode)
        or found.st_uid != os.getuid()
        or found.st_mode & 0o077
    ):
        raise RuntimeError(
            f"{directory} must be a directory that only this account can use. "
            "Remove it, or set ORCHESTRATOR_OPENCLAW_PLANNING_LOCK to another path."
        )


def _longest_wait_seconds() -> float:
    """Others may always be faster. After its workflow's time a request is refused."""

    return float(
        settings.WORKFLOW_BUDGET_MAX_DURATION_SECONDS
        or 2 * OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS
    )


class _Turn:
    """One request's wait for a place, without the sleeping itself."""

    def __init__(self, server: str, task_execution_id: Any) -> None:
        self._paths = _paths(server)
        self._task_execution_id = task_execution_id
        self._handles: List[Any] = []
        self._held: Any = None
        self._started_at = self._turn_at = time.monotonic()
        self._last_turn: Optional[int] = None
        self.diagnostics: Dict[str, Any] = {}

    def wait_seconds(self) -> Optional[float]:
        """Take a free place and return None, or say how long to sleep."""

        if not self._handles:
            _ensure_directory(self._paths[0].parent)
            for path in self._paths:
                self._handles.append(path.open("a", encoding="utf-8"))
        for path, handle in zip(self._paths, self._handles):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                continue
            self._held = handle
            # Shows the others that the queue moves.
            with suppress(OSError):
                os.utime(path)
            break
        now = time.monotonic()
        waited = now - self._started_at
        self.diagnostics = {
            "planning_lock_path": str(path),
            "planning_lock_wait_seconds": round(waited, 3),
        }
        if self._held is not None:
            if waited >= 1:
                _logger.info(
                    "[PROVIDER] waited %.1fs for other requests to the model server"
                    " task_execution_id=%s",
                    waited,
                    self._task_execution_id,
                )
            return None

        turn = max(os.fstat(handle.fileno()).st_mtime_ns for handle in self._handles)
        if turn != self._last_turn:
            self._last_turn, self._turn_at = turn, now
        limit = OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS
        remaining = limit - (now - self._turn_at)
        if _longest_wait_seconds() - waited < remaining:
            limit = _longest_wait_seconds()
            remaining = limit - waited
        if remaining > 0:
            return min(OPENCLAW_PLANNING_LOCK_POLL_SECONDS, remaining)
        self.diagnostics.update(
            planning_lock_acquire_timeout_seconds=limit,
            timeout_boundary="planning_lock_wait",
        )
        timeout_exc = TimeoutError(
            f"OpenClaw planning lock wait timed out after {limit:g}s: {path}"
        )
        timeout_exc.runtime_diagnostics = self.diagnostics  # type: ignore[attr-defined]
        raise timeout_exc

    def release(self) -> None:
        if self._held is not None:
            fcntl.flock(self._held.fileno(), fcntl.LOCK_UN)
        for handle in self._handles:
            handle.close()


@contextmanager
def _marked_as_held(server: str):
    token = _held_servers.set(_held_servers.get() | {server})
    try:
        yield
    finally:
        _held_servers.reset(token)


@asynccontextmanager
async def request_place(base_url: Any, *, task_execution_id: Any = None):
    """Hold one of the server's places. ``None`` stands for the OpenClaw CLI."""

    server = _server(base_url)
    if server in _held_servers.get():
        yield {}
        return
    turn = _Turn(server, task_execution_id)
    try:
        while (seconds := turn.wait_seconds()) is not None:
            await asyncio.sleep(seconds)
        with _marked_as_held(server):
            yield turn.diagnostics
    finally:
        turn.release()


@contextmanager
def blocking_request_place(base_url: Any, *, still_wanted: Callable[[], None]):
    """The same for a synchronous client; ``still_wanted`` raises when cancelled."""

    server = _server(base_url)
    if server in _held_servers.get():
        yield {}
        return
    turn = _Turn(server, None)
    try:
        while (seconds := turn.wait_seconds()) is not None:
            still_wanted()
            time.sleep(seconds)
        with _marked_as_held(server):
            yield turn.diagnostics
    finally:
        turn.release()


def takes_request_place(address: Callable[..., str]):
    """Let an adapter's send method wait for its server before its own time starts."""

    def decorate(send):
        @wraps(send)
        async def admitted(self, *args: Any, **kwargs: Any):
            try:
                base_url = address(self, kwargs.get("invocation_options"))
            except Exception:
                # Not configured: the method itself reports that and sends nothing.
                return await send(self, *args, **kwargs)
            async with request_place(
                base_url, task_execution_id=getattr(self, "task_execution_id", None)
            ):
                return await send(self, *args, **kwargs)

        return admitted

    return decorate
