"""P47-PORTABILITY-01: contained snapshot capacity.

Worker snapshot construction, the authenticated transport, Launcher admission
and staging are the production code.  The executor is a double that stages the
snapshot and runs nothing, so no test here needs Docker, a provider or
generated code.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import threading
import time
import uuid

import pytest

from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxExecutionContext,
    SandboxExecutionGateway,
    SandboxSnapshotRejected,
    build_workspace_snapshot,
)
from app.services.sandbox_bridge import docker_executor, staging
from app.services.sandbox_bridge.authorization import (
    execution_ref,
    input_sha256,
    operation_sha256,
)
from app.services.sandbox_bridge.contract import (
    CAPACITY,
    MAX_REQUEST_WIRE_BYTES,
    MAX_FRAME_BYTES,
    MAX_SNAPSHOT_BYTES,
    MAX_SNAPSHOT_FILE_BYTES,
    PREVIOUS_CAPACITY,
    MAX_SNAPSHOT_FILES,
    MAX_SNAPSHOT_PATH_CHARS,
    PYTEST_PROFILE,
    ExecutionRequest,
    ExecutionResult,
    decode_workspace_snapshot,
    encode_tool_invocation,
    snapshot_manifest_sha256,
)
from app.services.sandbox_bridge.staging import StagedWorkspace
from app.services.sandbox_bridge.transport import (
    MAX_FRAME,
    HostSocketLauncher,
    RequestNotSubmitted,
    SandboxClient,
    _canonical,
    _mac,
    _receive,
    _send,
)

KEY = b"k" * 32
AUTHORITY = {
    "task_execution_id": 7,
    "session_id": 3,
    "session_instance_id": "inst",
    "task_id": 5,
    "attempt_number": 1,
    "worker_identity": "host:1:start",
    "dispatch_fence": 1,
    "dispatch_celery_task_id": "celery",
}


def _entry(path: str, data: bytes) -> dict:
    return {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content": base64.b64encode(data).decode("ascii"),
    }


def _manifest_digest(entries) -> str:
    return snapshot_manifest_sha256(
        [[e["path"], e["size"], e["sha256"]] for e in entries]
    )


def _request(entries, epoch: int) -> ExecutionRequest:
    code = encode_tool_invocation("pytest", ["tests", "-q"])
    digest = _manifest_digest(entries)
    now, request_id = int(time.time()), str(uuid.uuid4())
    return ExecutionRequest(
        request_id,
        "5",
        execution_ref(7, 1),
        str(uuid.uuid4()),
        PYTEST_PROFILE,
        code,
        10,
        now,
        "a" * 64,
        version=3,
        authorization={
            "version": 1,
            **AUTHORITY,
            "operation_sha256": operation_sha256(
                execution_profile=PYTEST_PROFILE,
                code=code,
                timeout_seconds=10,
                snapshot_sha256=digest,
            ),
            "input_sha256": input_sha256(code, digest),
            "nonce": request_id,
            "issued_at": now,
            "expires_at": now + 20,
            "launcher_epoch": epoch,
        },
        workspace_snapshot=entries,
    )


class _Launcher:
    """The production Launcher on a real socket; the executor only stages."""

    def __init__(self, tmp_path: Path):
        import os

        self.staging_root = tmp_path / "staging"
        self.materialized: list[dict[str, bytes]] = []
        directory = tmp_path / "s"
        directory.mkdir(mode=0o700)
        self.socket_path = directory / "l.sock"
        self.server = HostSocketLauncher(
            self.socket_path,
            KEY,
            os.geteuid(),
            self._execute,
            tmp_path / "ledger.sqlite3",
        )
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(self.stop,), daemon=True
        )

    def _execute(self, request, _cancel):
        files, _digest = decode_workspace_snapshot(request.workspace_snapshot)
        staged = StagedWorkspace(self.staging_root, request.code, files)
        try:
            source = staged.source_path
            self.materialized.append(
                {
                    path.relative_to(source).as_posix(): path.read_bytes()
                    for path in source.rglob("*")
                    if path.is_file()
                }
            )
        finally:
            staged.cleanup()
        return ExecutionResult(request.request_id, "SUCCESS", 0, "", "")

    def __enter__(self):
        self.thread.start()
        self.client = SandboxClient(self.socket_path, KEY)
        self.epoch = self.client.launcher_epoch()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        self.thread.join(5)

    def send_raw(self, wire: dict) -> dict:
        """Authenticated wire that skips the sender's own contract check."""

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(self.socket_path))
            _send(
                sock,
                {
                    "operation": "execute",
                    "request": wire,
                    "mac": _mac(KEY, _canonical(wire)),
                },
            )
            return _receive(sock)


def _tree(tmp_path: Path, files: dict[str, bytes]) -> Path:
    root = tmp_path / "tree"
    root.mkdir()
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root.resolve()


@pytest.fixture
def larger_launcher(monkeypatch):
    monkeypatch.setattr(sandbox_gateway, "snapshot_capacity", lambda: CAPACITY)


# B, C, G -------------------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        {f"pkg/m{i:03d}.py": b"x = 1\n" for i in range(300)},
        {"uv.lock": b"l" * 650_000, "tests/test_a.py": b"def test(): pass\n"},
        {f"docs/img{i}.png": b"\x89PNG\0\xff" * 35_000 for i in range(11)},
    ],
    ids=["over-256-files", "file-over-256-KiB", "total-over-1-MiB-binary"],
)
def test_previously_refused_repository_reaches_sandbox_staging(tmp_path, files):
    root = _tree(tmp_path, files)
    entries, digest = build_workspace_snapshot(root)
    assert digest == _manifest_digest(entries)

    with _Launcher(tmp_path) as launcher:
        result = launcher.client.execute(_request(entries, launcher.epoch))

    assert (result.execution_status, result.error_code) == ("SUCCESS", None)
    assert launcher.materialized == [files]
    assert list(launcher.staging_root.iterdir()) == []


def test_largest_ascii_snapshot_fits_the_transport_frame(tmp_path):
    size = MAX_SNAPSHOT_BYTES // MAX_SNAPSHOT_FILES
    # 15 one-byte directory names keep the depth bound; the leaf fills the rest.
    entries = [
        _entry(
            "d/" * 15 + f"{i:04d}".ljust(MAX_SNAPSHOT_PATH_CHARS - 30, "n"), b"x" * size
        )
        for i in range(MAX_SNAPSHOT_FILES)
    ]
    assert sum(e["size"] for e in entries) == MAX_SNAPSHOT_BYTES
    assert {len(e["path"]) for e in entries} == {MAX_SNAPSHOT_PATH_CHARS}

    wire = _request(entries, 9).to_wire()
    assert len(json.dumps(wire, separators=(",", ":"))) <= MAX_REQUEST_WIRE_BYTES
    assert MAX_REQUEST_WIRE_BYTES < MAX_FRAME == MAX_FRAME_BYTES

    with _Launcher(tmp_path) as launcher:
        result = launcher.client.execute(_request(entries, launcher.epoch))
    assert result.execution_status == "SUCCESS"
    assert len(launcher.materialized[0]) == MAX_SNAPSHOT_FILES


# D, I ----------------------------------------------------------------------


def _too_many():
    return {f"f{i:05d}.py": b"" for i in range(MAX_SNAPSHOT_FILES + 1)}


def _too_large_file():
    return {"big.py": b"#" * (MAX_SNAPSHOT_FILE_BYTES + 1)}


def _too_large_total():
    count = MAX_SNAPSHOT_BYTES // MAX_SNAPSHOT_FILE_BYTES
    files = {f"f{i}.py": b"#" * MAX_SNAPSHOT_FILE_BYTES for i in range(count)}
    return {**files, "z.py": b"#"}


@pytest.mark.parametrize(
    "make, worker_reason, launcher_reason",
    [
        (_too_many, "snapshot_file_count_exceeded", "invalid_snapshot_size"),
        (_too_large_file, "snapshot_file_too_large", "snapshot_file_too_large"),
        (_too_large_total, "snapshot_too_large", "snapshot_too_large"),
    ],
)
def test_oversized_snapshot_is_refused_by_worker_and_launcher(
    tmp_path, larger_launcher, make, worker_reason, launcher_reason
):
    files = make()
    with pytest.raises(SandboxSnapshotRejected) as refused:
        build_workspace_snapshot(_tree(tmp_path, files))
    assert refused.value.reason == worker_reason

    entries = [_entry(name, data) for name, data in sorted(files.items())]
    with _Launcher(tmp_path) as launcher:
        # The Launcher enforces the bound itself; it does not trust the Worker.
        reply = launcher.send_raw(dict(_request(entries, launcher.epoch).__dict__))
    assert (reply["execution_status"], reply["error_code"]) == (
        "REJECTED",
        launcher_reason,
    )
    assert launcher.materialized == []


def test_snapshot_over_the_wire_bound_is_reported_as_never_submitted(
    tmp_path, monkeypatch
):
    # Each path character needs 12 wire bytes, so the entry bounds alone do
    # not keep this snapshot inside the frame.
    size = MAX_SNAPSHOT_BYTES // MAX_SNAPSHOT_FILES
    entries = [
        _entry(f"{i:04d}" + "\U0001f600" * 200, b"x" * size)
        for i in range(MAX_SNAPSHOT_FILES)
    ]
    _files, digest = decode_workspace_snapshot(entries)

    class Client(SandboxClient):
        def launcher_epoch(self):
            return 9

        def _connect_before_submission(self):
            raise AssertionError("connected")

    client = Client(tmp_path / "absent.sock", KEY)
    with pytest.raises(RequestNotSubmitted, match="request_too_large"):
        client.execute(_request(entries, 9))

    monkeypatch.setattr(
        sandbox_gateway,
        "resolve_attempt_authority",
        lambda _context: dict(AUTHORITY),
    )
    outcome = SandboxExecutionGateway(client)._execute(
        SandboxExecutionContext(
            db=None,
            task_execution_id=7,
            session_id=3,
            task_id=5,
            session_instance_id="inst",
        ),
        PYTEST_PROFILE,
        encode_tool_invocation("pytest", ["tests"]),
        10,
        snapshot=entries,
        snapshot_sha256=digest,
    )
    assert not outcome.accepted
    assert outcome.reason == "request_not_submitted:request_too_large"
    assert outcome.execution_kind == "not_started"


# F -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, target",
    [
        ("internal_dir", "pkg"),
        ("absolute", "/etc/hostname"),
        ("escaping", "../outside.txt"),
        ("broken", "missing.py"),
        ("cycle", "cycle"),
        ("pkg/loop", ".."),
    ],
)
def test_symlinks_that_are_not_workspace_files_stay_refused(tmp_path, name, target):
    (tmp_path / "outside.txt").write_text("host content")
    root = _tree(tmp_path, {"pkg/a.py": b"", "top.py": b""})
    (root / name).symlink_to(target)
    with pytest.raises(SandboxSnapshotRejected, match="snapshot_symlink_rejected"):
        build_workspace_snapshot(root)


@pytest.mark.parametrize(
    "name, target", [("internal.py", "pkg/a.py"), ("pkg/parent.py", "../top.py")]
)
def test_a_link_to_a_workspace_file_is_sent_as_its_content(tmp_path, name, target):
    root = _tree(tmp_path, {"pkg/a.py": b"A = 1\n", "top.py": b"A = 1\n"})
    (root / name).symlink_to(target)
    entries, _ = build_workspace_snapshot(root)
    sent = {entry["path"]: base64.b64decode(entry["content"]) for entry in entries}
    assert sent[name] == b"A = 1\n"


# H -------------------------------------------------------------------------


def test_failed_materialization_leaves_nothing_and_starts_no_sandbox(
    tmp_path, monkeypatch
):
    entries = [_entry(f"pkg/m{i:03d}.py", b"x = 1\n") for i in range(600)]
    real, written = staging.StagedWorkspace._write_readonly, []

    def failing(path, data):
        if len(written) == 400:
            raise OSError(28, "No space left on device")
        written.append(path)
        real(path, data)

    monkeypatch.setattr(
        staging.StagedWorkspace, "_write_readonly", staticmethod(failing)
    )

    def no_process(*_args, **_kwargs):
        raise AssertionError("sandbox started")

    monkeypatch.setattr(docker_executor.subprocess, "Popen", no_process)
    root = tmp_path / "staging"
    result = docker_executor.DockerExecutor(root).execute(
        _request(entries, 9), threading.Event()
    )

    assert (result.execution_status, result.error_code) == ("INTERNAL_ERROR", "OSError")
    assert len(written) == 400 and not any(path.exists() for path in written)
    assert list(root.iterdir()) == []


def test_interrupted_transfer_is_never_executed(tmp_path):
    entries = [_entry(f"m{i:03d}.py", b"x" * 4096) for i in range(600)]
    with _Launcher(tmp_path) as launcher:
        wire = _request(entries, launcher.epoch).to_wire()
        frame = _canonical(
            {
                "operation": "execute",
                "request": wire,
                "mac": _mac(KEY, _canonical(wire)),
            }
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(launcher.socket_path))
            sock.sendall(struct.pack("!I", len(frame)) + frame[: len(frame) // 2])
            sock.shutdown(socket.SHUT_WR)
            reply = _receive(sock)
        # The Launcher stays usable afterwards.
        ok = launcher.client.execute(_request(entries[:1], launcher.epoch))
    assert reply["execution_status"] == "REJECTED"
    assert reply["error_code"] == "incomplete_frame"
    assert ok.execution_status == "SUCCESS"
    assert len(launcher.materialized) == 1


def test_changed_snapshot_content_is_refused_before_staging(tmp_path):
    entries = [_entry(f"m{i:03d}.py", b"x = 1\n") for i in range(400)]
    with _Launcher(tmp_path) as launcher:
        wire = _request(entries, launcher.epoch).to_wire()
        changed = [*entries[:-1], _entry("m399.py", b"x = 2\n")]
        reply = launcher.send_raw({**wire, "workspace_snapshot": changed})
    assert (reply["execution_status"], reply["error_code"]) == (
        "REJECTED",
        "operation_digest_mismatch",
    )
    assert launcher.materialized == []


# P51-ENV-54: larger limits, and a Launcher that does not have them ---------


@pytest.fixture
def configured(tmp_path, monkeypatch):
    """The application's own settings for the Launcher at ``launcher.sock``."""

    key = tmp_path / "bridge.key"
    key.write_text(KEY.hex())
    key.chmod(0o600)
    monkeypatch.setattr(sandbox_gateway, "_CAPACITY", {})
    monkeypatch.setenv("SANDBOX_BRIDGE_KEY_FILE", str(key))
    return lambda path: monkeypatch.setenv("SANDBOX_BRIDGE_SOCKET", str(path))


def test_a_compiled_file_over_the_previous_limit_reaches_staging(tmp_path, configured):
    files = {"native.so": b"\0" * (5 * 1024 * 1024), "tests/test_a.py": b"x = 1\n"}
    root = _tree(tmp_path, files)
    with _Launcher(tmp_path) as launcher:
        configured(launcher.socket_path)
        assert sandbox_gateway.snapshot_capacity() == CAPACITY
        entries, _digest = build_workspace_snapshot(root)
        result = launcher.client.execute(_request(entries, launcher.epoch))

    assert result.execution_status == "SUCCESS"
    assert launcher.materialized == [files]


def test_a_launcher_without_the_question_keeps_the_previous_limits(
    tmp_path, configured
):
    path = tmp_path / "old.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    asked = []

    def answer():
        conn, _ = server.accept()
        with conn:
            asked.append(_receive(conn)["operation"])
            refused = ExecutionResult(
                "invalid", "REJECTED", None, "", "", error_code="invalid_envelope"
            )
            _send(conn, dict(refused.__dict__))

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    configured(path)
    root = _tree(tmp_path, {"native.so": b"\0" * (2 * 1024 * 1024), "a.py": b"x = 1\n"})
    # Asked once; both snapshots use the answer.
    for _ in range(2):
        entries, _digest = build_workspace_snapshot(root)
        assert [entry["path"] for entry in entries] == ["a.py"]
    assert sandbox_gateway.snapshot_capacity() == PREVIOUS_CAPACITY
    thread.join(5)
    server.close()
    assert asked == ["capacity"]


def test_an_answer_with_another_key_does_not_raise_the_limits(tmp_path):
    with _Launcher(tmp_path) as launcher:
        client = SandboxClient(launcher.socket_path, b"w" * 32)
        assert client.snapshot_capacity() == PREVIOUS_CAPACITY


def test_no_launcher_means_the_previous_limits_until_one_answers(tmp_path, configured):
    configured(tmp_path / "absent.sock")
    assert sandbox_gateway.snapshot_capacity() == PREVIOUS_CAPACITY
    assert sandbox_gateway._CAPACITY == {}
