"""P43-PRODUCT-22-C2-C3B: release identity, pin worksheet and Worker launch line.

Offline. Also the shared lab of other suites: the restricted Worker environment
and the real ``execute_orchestration_task`` body through Celery's eager tracer
after the gates ``apply_async`` enforces. Every TCP connect is refused and
recorded, standing in for the internal no-provider network.
"""

from __future__ import annotations

import asyncio
import json
import os
import pwd
import re
import shlex
import socket
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from celery.app.task import Task as CeleryTask
from pydantic import TypeAdapter
import pytest

from app import celery_app as celery_module
from app.config import settings
from app.services.agents.agent_runtime import (
    BackendRole,
    RuntimeCapabilityError,
    create_agent_runtime,
)
from app.services.orchestration import controlled_worker_identity, worker_identity
from app.tasks import worker
from app.tests import test_p43_product22_c2_c2b_sandbox_slice as c2b
from app.tests.test_p43_product22_c2_c1_worker_foundation import (
    _make_contract_fixture,
    _run_entrypoint,
    _skip_if_host_exposes_privileged_socket,
)

host, FakeDocker = c2b.host, c2b.FakeDocker

REPO = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO / "scripts" / "worker-entrypoint.sh"
QUEUE = "orchestrator-c2-c1-test"
INSTANCE = "c2-c1-c3b-offline"


def _c2_environment(root: Path) -> dict[str, str]:
    dirs = {name: root / name for name in ("db", "runtime", "checkpoints", "identity")}
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    lines = (REPO / "config" / "worker-c2-live.env.example").read_text().splitlines()
    env = dict(
        line.split("=", 1) for line in lines if line and not line.startswith("#")
    )
    env.update(
        WORKER_INSTANCE_ID=INSTANCE,
        CONTROLLED_WORKER_NODE_IDENTITY=f"orchestrator-worker-c2-c1@{INSTANCE}",
        CELERY_BROKER_URL="redis://p43-c2-redis:6379/9",
        CELERY_RESULT_BACKEND="redis://p43-c2-redis:6379/10",
        CELERY_BROKER_PASSWORD="offline-test-only",
        WORKER_APP_ROOT=str(REPO),
        WORKER_SOURCE_ROOT=str(REPO),
        WORKER_DATABASE_DIR=str(dirs["db"]),
        WORKER_RUNTIME_ROOT=str(dirs["runtime"]),
        WORKER_CHECKPOINT_DIR=str(dirs["checkpoints"]),
        WORKER_IDENTITY_ROOT=str(dirs["identity"]),
        DATABASE_URL=f"sqlite:///{dirs['db']}/orchestrator.db",
        RUNTIME_ROOT=str(dirs["runtime"]),
        CHECKPOINT_DIR=str(dirs["checkpoints"]),
        WORKSPACE_ROOT=str(root / "workspace"),
        LOW_RESOURCE_SINGLE_MODEL="false",
        EXECUTION_CONTEXT_TOKENS="65536",
    )
    # Launcher material reaches the environment only at delivery, see below.
    env.pop("SANDBOX_BRIDGE_SOCKET")
    env.pop("SANDBOX_BRIDGE_KEY_FILE")
    return env


@pytest.fixture
def c2_env(tmp_path, monkeypatch):
    env = _c2_environment(tmp_path / "c2")
    for name in ("SANDBOX_BRIDGE_SOCKET", "SANDBOX_BRIDGE_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    # Effective settings mirror the container environment. Coerce through the
    # declared field type: the host .env must not supply what the container
    # env lacks (CI has no .env, so Optional fields there are None).
    fields = type(settings).model_fields
    for name, value in env.items():
        if name in fields:
            coerced = TypeAdapter(fields[name].annotation).validate_python(value)
            monkeypatch.setattr(settings, name, coerced)
    monkeypatch.setattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", 65536)
    monkeypatch.setattr(settings, "EXECUTION_ENABLED", False)
    monkeypatch.setattr(settings, "DEV_API_ONLY", False)
    monkeypatch.setattr(
        "app.services.workspace.system_settings.settings.RUNTIME_ROOT",
        env["RUNTIME_ROOT"],
    )
    return env


@pytest.fixture
def no_network(monkeypatch):
    """No provider (or any TCP peer) is reachable; record every attempt.

    On the internal C2 network an unknown host such as ``model-provider``
    fails name resolution, so lookups are recorded as well as connects.
    """

    attempts: list[Any] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(("connect", address))
            raise ConnectionRefusedError("C2 internal network: no TCP peer")
        return real_connect(self, address)

    def connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(("connect", address))
            return 111
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host not in (None, "localhost", "127.0.0.1", "::1"):
            attempts.append(("resolve", host))
            raise socket.gaierror(socket.EAI_NONAME, "C2 internal network")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return attempts


@pytest.fixture
def no_local_step_execution(monkeypatch):
    """Fail on any local interpreter or step-command process; record the rest.

    The Runtime Workspace allocator legitimately runs Orchestrator-built
    ``git`` argv (C2-C2B: not migrated); nothing may run the step locally.
    """

    from app.services.orchestration.execution import execution_flow

    seen: list[list[str]] = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def _check(args, kwargs):
        argv = args[0] if args else kwargs.get("args")
        tokens = [str(argv)] if isinstance(argv, (str, bytes)) else list(argv)
        tokens = [str(item) for item in tokens]
        seen.append(tokens)
        joined = " ".join(tokens)
        if "sys.exit" in joined or Path(tokens[0]).name.startswith("python"):
            raise AssertionError(f"local execution fallback attempted: {joined}")

    def run(*args, **kwargs):
        _check(args, kwargs)
        return real_run(*args, **kwargs)

    class Popen(real_popen):
        def __init__(self, *args, **kwargs):
            _check(args, kwargs)
            super().__init__(*args, **kwargs)

    def portable(*_args, **_kwargs):
        raise AssertionError("local execution fallback attempted: portable")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(execution_flow, "_execute_portable_posix_command", portable)
    return seen


def _eager_delivery(monkeypatch, db_session_factory, start_worker_launcher):
    """Real publication gates, then the real task body via the eager tracer.

    The Launcher socket/key reach the environment only at Worker delivery.
    """

    real_task = worker.execute_orchestration_task
    deliveries: list[dict[str, Any]] = []

    def apply_async(*, kwargs, task_id=None, **options):
        celery_module._require_execution_enabled(disposable_publication=True)
        celery_module._validate_disposable_publication(
            task_name=real_task.name, queue_name=options.get("queue") or QUEUE
        )
        deliveries.append({"kwargs": dict(kwargs), "task_id": task_id})
        start_worker_launcher()
        result = CeleryTask.apply(
            real_task, kwargs=kwargs, task_id=task_id, routing_key=QUEUE
        )
        deliveries[-1]["result"] = result.result
        return SimpleNamespace(id=task_id)

    monkeypatch.setattr(
        worker,
        "execute_orchestration_task",
        SimpleNamespace(
            name=real_task.name,
            apply_async=apply_async,
            # Handed to the completion coordinator; a manual one-Task Session
            # must never auto-advance.
            delay=lambda **_kw: pytest.fail("unexpected follow-up dispatch"),
        ),
    )
    monkeypatch.setattr(worker, "get_db_session", db_session_factory)
    # The pin/boot-manifest identity is proven by its own suites and the live
    # run; this offline process has no Worker boot manifest.
    monkeypatch.setattr(
        celery_module, "_require_fresh_disposable_worker_identity", lambda: None
    )
    monkeypatch.setattr(settings, "CONTROLLED_WORKER_IDENTITY_REQUIRED", False)
    return deliveries


def test_c2_fixture_disables_low_resource_single_model(c2_env):
    """The disposable C2 launcher path must not inherit host provider mode."""

    assert settings.LOW_RESOURCE_SINGLE_MODEL is False


def test_c2_fixture_has_execution_context_capacity(c2_env):
    """The disposable C2 path must not inherit a provider-sized context cap."""

    assert settings.EXECUTION_CONTEXT_TOKENS >= 16_000


@pytest.mark.parametrize("execution_context_tokens", [None, 8192])
def test_provider_dependent_execution_still_requires_verified_context(
    c2_env, no_network, monkeypatch, db_session_factory, execution_context_tokens
):
    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", execution_context_tokens)
    db = db_session_factory()
    try:
        runtime = create_agent_runtime(
            db, session_id=None, task_id=None, role=BackendRole.EXECUTION
        )
        with pytest.raises(RuntimeCapabilityError) as exc_info:
            asyncio.run(runtime.execute_task("provider-dependent execution"))
        assert exc_info.value.code == "provider_context_insufficient"
        assert no_network == []
    finally:
        db.close()


# --- Worker image release identity and candidate pin -----------------------

STAGING_SCRIPT = REPO / "scripts" / "verification" / "f0r1.sh"
# What an operator does with a worksheet: approve its proposed pin for a while.
APPROVE_PIN = """\
import datetime as dt, json, sys
sheet = json.load(sys.stdin)
assert sheet["validation"]["result"] == "VALID", sheet["validation"]
now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
stamp = lambda t: t.isoformat().replace("+00:00", "Z")
pin = dict(sheet["proposed_pin_body"])
pin["approval"] = {"operator_identity": sys.argv[1],
                   "approval_id": "test-" + now.strftime("%Y%m%dT%H%M%SZ"),
                   "approved_at": stamp(now), "expires_at": stamp(now + dt.timedelta(hours=4))}
print(json.dumps(pin, sort_keys=True))
"""


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _dockerfile_modes(root: Path, *, keep_exec_bit: bool = True) -> None:
    """Apply Dockerfile.worker's release permissions to a staged context."""

    for current, dirs, files in os.walk(root):
        for name in files:
            path = Path(current) / name
            executable = keep_exec_bit and path.stat().st_mode & stat.S_IXUSR
            path.chmod(0o555 if executable else 0o444)
        Path(current).chmod(0o555)


def _restore_writable(root: Path) -> None:
    """Add only the owner write bit back, keeping each file's exec bit."""

    for current, dirs, files in os.walk(root):
        for path in (Path(current), *(Path(current) / name for name in files)):
            path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)


def _stage(release: Path) -> tuple[Path, str, str]:
    """A release as f0r1.sh stages it: git archive plus its identity writer."""

    head, tree = _git("rev-parse", "HEAD"), _git("rev-parse", "HEAD^{tree}")
    release.mkdir(parents=True)
    subprocess.run(
        [
            "bash",
            "-c",
            'set -o pipefail; source "$0" plan >/dev/null; git -C "$1" archive "$2" |'
            ' tar -x --no-same-owner -C "$4" && write_release_identity "$@"',
            str(STAGING_SCRIPT),
            str(REPO),
            head,
            tree,
            str(release),
        ],
        check=True,
    )
    return release, head, tree


def test_host_source_provenance_does_not_execute_candidate_modules_as_root():
    host_script = (REPO / "scripts/maintenance/p43_sandbox_bridge_host.sh").read_text(
        encoding="utf-8"
    )

    # The verifier is committed inline code; provenance checks must not import
    # candidate Python from either the writable checkout or the staged tree.
    assert "importlib" not in host_script
    assert "worker_identity._release_identity" not in host_script
    assert "release content does not reproduce expected Git tree" in host_script
    assert '"$s" == "$REPO"/*' in host_script


def test_host_release_verifier_allows_directory_links_but_rejects_unsafe_entries(
    staged_release, tmp_path
):
    """Actual stager output passes the corrected Host metadata predicate."""
    host_script = (REPO / "scripts/maintenance/p43_sandbox_bridge_host.sh").read_text(
        encoding="utf-8"
    )
    verifier = re.search(
        r"python3 -I - \"\$REPO\".*?<<'PY'\n(.*?)\nPY", host_script, re.S
    )
    assert verifier is not None
    predicate = verifier.group(1)
    assert "stat.S_ISREG(info.st_mode) and info.st_nlink != 1" in predicate

    root = staged_release[0]
    entries = [root, *root.rglob("*")]
    for path in entries:
        if path.is_dir():
            path.chmod(0o555)
        elif path.is_file():
            path.chmod(0o555 if path.stat().st_mode & stat.S_IXUSR else 0o444)
    directories = [path for path in entries if path.is_dir()]
    regular_files = [path for path in entries if path.is_file()]
    assert any(path.stat().st_nlink > 1 for path in directories)

    def unsafe(path):
        return (
            path.is_symlink()
            or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o222
            or (path.is_file() and path.stat().st_nlink != 1)
        )

    assert all(not unsafe(path) for path in entries)
    # The prior unconditional nlink check rejects the actual directory metadata.
    assert any(path.stat().st_nlink != 1 for path in directories)
    if os.geteuid() == 0:
        file = regular_files[0]
        alias = tmp_path / "outside-hardlink"
        os.link(file, alias)
        assert unsafe(file)
        alias.unlink()
        file.chmod(0o644)
        assert unsafe(file)


@pytest.fixture(scope="module")
def staged_release(tmp_path_factory):
    staged = _stage(tmp_path_factory.mktemp("c2-release") / "context")
    try:
        yield staged
    finally:
        _restore_writable(staged[0])


def test_staged_image_release_reproduces_the_committed_identity(staged_release):
    release, head, tree = staged_release
    assert head == _git("rev-parse", "HEAD")
    assert tree == _git("rev-parse", "HEAD^{tree}")
    assert not (release / ".git").exists() and not (release / ".env").exists()
    try:
        _dockerfile_modes(release)
        assert worker_identity._source_identity(release) == ((), head, tree)
    finally:
        _restore_writable(release)


def test_flattened_exec_bits_or_changed_bytes_do_not_match_the_release(tmp_path):
    release, head, tree = _stage(tmp_path / "context")
    try:
        # The previous Dockerfile chmod (every file 0444) loses Git's 100755.
        _dockerfile_modes(release, keep_exec_bit=False)
        dirty, _, actual = worker_identity._source_identity(release)
        assert actual != tree and dirty == (f"release_tree_mismatch:{actual}",)
    finally:
        _restore_writable(release)
    release, head, tree = _stage(tmp_path / "changed")
    marker = release / "app" / "config.py"
    marker.write_bytes(marker.read_bytes() + b"# uncommitted\n")
    try:
        _dockerfile_modes(release)
        with pytest.raises(worker_identity.CandidateManifestError, match="dirty"):
            worker_identity.build_candidate_source_manifest(
                release, launcher_identity=_launcher(release)
            )
    finally:
        _restore_writable(release)


def _celery_argv(node: str) -> list[str]:
    return [
        "-A",
        "app.celery_app",
        "worker",
        f"--queues={QUEUE}",
        "--pool=solo",
        "--concurrency=1",
        "--loglevel=INFO",
        f"--hostname={node}",
    ]


def _launcher(release: Path) -> dict[str, Any]:
    celery = REPO / "venv" / "bin" / "celery"
    return worker_identity.worker_source_launcher_identity(
        release,
        executable=sys.executable,
        argv=[str(celery), *_celery_argv("orchestrator-worker-c2-c1@c2-c1-x")],
    )


def test_candidate_pin_worksheet_derives_from_the_staged_release(
    staged_release, tmp_path, monkeypatch, c2_env, db_session_factory
):
    """The existing worksheet, run from the release itself, pins that release."""

    release, head, tree = staged_release
    interpreter = sys.executable
    celery = tmp_path / "celery"
    celery.write_text(f"#!{interpreter}\n", encoding="utf-8")
    celery.chmod(0o755)
    node = f"orchestrator-worker-c2-c1@{INSTANCE}"
    context = tmp_path / "launcher-context.json"
    context.write_text(
        json.dumps(
            {
                "context_schema_version": 1,
                "launcher": "celery-worker",
                "interpreter": interpreter,
                "script": str(celery),
                "args": _celery_argv(node),
                "cwd": str(release),
                "worker_node_identity": node,
            }
        ),
        encoding="utf-8",
    )
    env = {
        **c2_env,
        "WORKER_APP_ROOT": str(release),
        "WORKER_SOURCE_ROOT": str(release),
        "CONTROLLED_WORKER_NODE_IDENTITY": node,
    }
    worksheet_path = tmp_path / "worksheet.json"
    try:
        _dockerfile_modes(release)
        generation = [
            interpreter,
            "-m",
            "scripts.maintenance.worker_pin_worksheet",
            "--source-root",
            str(release),
            "--expected-head",
            head,
            "--expected-tree",
            tree,
            "--launcher-context",
            str(context),
        ]
        out = subprocess.run(
            [
                "bash",
                "-c",
                f"{shlex.join(generation)} > {shlex.quote(str(worksheet_path))}",
            ],
            cwd=release,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        approved = subprocess.run(
            [
                "bash",
                "-c",
                f"{shlex.join([interpreter, '-c', APPROVE_PIN, 'operator'])} < {shlex.quote(str(worksheet_path))}",
            ],
            cwd=release,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        _restore_writable(release)
    assert approved.returncode == 0, approved.stderr[-2000:]
    pin = json.loads(approved.stdout)
    sheet = json.loads(worksheet_path.read_text(encoding="utf-8"))
    assert sheet["approval_state"] == "NOT_APPROVED"
    assert (pin["candidate_head"], pin["candidate_tree"]) == (head, tree)
    assert pin["source_root"] == str(release)
    assert pin["worker_node_identity"] == node
    assert pin["approval"]["operator_identity"] == "operator"
    assert pin["approval"]["approval_id"].startswith("test-")
    assert pin["launcher_identity"]["argv"][-1] == f"--hostname={node}"
    assert "--pool=solo" in pin["launcher_identity"]["argv"]

    try:
        _dockerfile_modes(release)
        candidate_manifest = worker_identity.build_candidate_source_manifest(
            release,
            launcher_identity=sheet["OBSERVED_SOURCE"]["digest_launcher_identity"],
            expected_head=head,
            expected_tree=tree,
        )
    finally:
        _restore_writable(release)

    # Feed the worksheet-produced pin through the production Worker loader and
    # boot verifier using a representative matching runtime identity.
    pin_dir = tmp_path / "run-secrets"
    protected_root = tmp_path / "protected-identity"
    identity_dir = tmp_path / "runtime/worker-identities"
    pin_dir.mkdir()
    protected_root.mkdir()
    pin_dir.chmod(0o700)
    protected_root.chmod(0o700)
    approved_pin_path = pin_dir / "worker-pin.json"
    approved_pin_path.write_text(approved.stdout, encoding="utf-8")
    approved_pin_path.chmod(0o444)
    pin_load = worker_identity.load_candidate_identity_pin(
        approved_pin_path,
        source_root=release,
        runtime_root=protected_root,
        require_outside_runtime=True,
    )
    assert pin_load.status == worker_identity.PIN_LOADED, pin_load.reasons
    assert set(pin["approval"]) == {
        "operator_identity",
        "approval_id",
        "approved_at",
        "expires_at",
    }
    in_root_pin = protected_root / "worker-pin.json"
    in_root_pin.write_text(approved.stdout, encoding="utf-8")
    in_root_pin.chmod(0o444)
    rejected_path = worker_identity.load_candidate_identity_pin(
        in_root_pin,
        source_root=release,
        runtime_root=protected_root,
        require_outside_runtime=True,
    )
    assert rejected_path.status == worker_identity.PIN_INVALID
    assert rejected_path.reasons == ("candidate_pin_path_not_independent",)

    assert candidate_manifest.source_manifest_digest == pin["source_manifest_digest"]
    module_by_name = {
        module.module_name: module for module in candidate_manifest.resolved_modules
    }

    def loaded_candidate_modules(candidate):
        records = []
        for name in candidate.affected_modules:
            module = module_by_name[name]
            record = {
                "module_name": name,
                "expected_source_path": module.expected_source_path,
                "resolved_source_path": module.expected_source_path,
                "expected_source_sha256": module.source_sha256,
                "source_sha256": module.source_sha256,
                "loaded": True,
            }
            if name == worker_identity.EVALUATOR_MODULE_NAME:
                record["evaluator_identity_status"] = (
                    worker_identity.LOADED_MODULE_IDENTITY_VERIFIED
                )
            records.append(record)
        return tuple(records)

    monkeypatch.setattr(
        worker_identity, "capture_loaded_module_provenance", loaded_candidate_modules
    )
    launcher = pin["launcher_identity"]
    process = worker_identity.ProcessIdentity(
        pid=501,
        linux_boot_id="p43-pin-verification-probe",
        start_ticks="501",
        executable=launcher["executable"],
        cwd=launcher["cwd"],
        argv=tuple(launcher["argv"]),
        ppid=1,
        pgid=501,
        sid=501,
    )
    configuration_probe = subprocess.run(
        [
            interpreter,
            "-c",
            "import json; from scripts.maintenance.worker_pin_worksheet "
            "import _configuration_identity; "
            "print(json.dumps(_configuration_identity(1)))",
        ],
        cwd=release,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert configuration_probe.returncode == 0, configuration_probe.stderr[-2000:]
    runtime_configuration = tuple(json.loads(configuration_probe.stdout))
    assert runtime_configuration[0] == pin["configuration_fingerprint"]
    projection = runtime_configuration[1]
    assert projection["schema_version"] == pin["configuration_schema_version"]
    assert projection["projection_policy_id"] == pin["configuration_policy_id"]

    def create_boot(pin_result, target_dir):
        try:
            _dockerfile_modes(release)
            return worker_identity.create_worker_boot_identity(
                source_root=release,
                identity_dir=target_dir,
                candidate_manifest=candidate_manifest,
                candidate_pin_load=pin_result,
                worker_node_identity=pin["worker_node_identity"],
                registered_tasks=worker_identity.EXPECTED_TASK_REGISTRATIONS,
                configuration_fingerprint=runtime_configuration,
                process_identity=process,
                child_identities=(),
            )
        finally:
            _restore_writable(release)

    _manifest_path, boot = create_boot(pin_load, identity_dir)
    assert boot.identity_status == worker_identity.IDENTITY_VERIFIED
    assert boot.candidate_pin_status == worker_identity.PIN_MATCHED

    try:
        _dockerfile_modes(release)
        # Exercise the production dispatch-time identity resolver against the
        # worksheet pin and boot record above. Only the OS process snapshot is
        # represented; the binding and source-manifest checks remain production.
        monkeypatch.setattr(
            worker_identity,
            "capture_process_identity",
            lambda pid, **kwargs: process if pid == process.pid else None,
        )
        binding = controlled_worker_identity.current_controlled_worker_identity_binding(
            source_root=release,
            runtime_root=tmp_path / "runtime",
            pin_path=approved_pin_path,
            pin_protected_root=protected_root,
            expected_node_identity=pin["worker_node_identity"],
            require_responsive=False,
        )
        assert binding["source_manifest_digest"] == pin["source_manifest_digest"]

        wrong_digest_pin = replace(pin_load.pin, source_manifest_digest="0" * 64)
        wrong_digest_candidate, wrong_digest_reasons = (
            controlled_worker_identity.verify_candidate_pin_source(
                source_root=release, pin=wrong_digest_pin
            )
        )
        assert wrong_digest_candidate is None
        assert "expected_source_manifest_digest_mismatch" in wrong_digest_reasons

        for field in ("candidate_head", "candidate_tree"):
            value = getattr(pin_load.pin, field)
            wrong_value = ("0" if value[0] != "0" else "1") + value[1:]
            wrong_pin = replace(pin_load.pin, **{field: wrong_value})
            wrong_candidate, _ = controlled_worker_identity.verify_candidate_pin_source(
                source_root=release, pin=wrong_pin
            )
            assert wrong_candidate is None, field

        with pytest.raises(controlled_worker_identity.ControlledWorkerIdentityError):
            controlled_worker_identity.current_controlled_worker_identity_binding(
                source_root=release,
                runtime_root=tmp_path / "runtime",
                pin_path=approved_pin_path,
                pin_protected_root=protected_root,
                expected_node_identity=pin["worker_node_identity"] + "-wrong",
                require_responsive=False,
            )

    finally:
        _restore_writable(release)

    mismatched_pin = dict(pin)
    mismatched_pin["candidate_tree"] = (
        "1" if pin["candidate_tree"][0] != "1" else "2"
    ) + pin["candidate_tree"][1:]
    mismatch_dir = tmp_path / "mismatched-pin"
    mismatch_dir.mkdir(mode=0o700)
    mismatch_dir.chmod(0o700)
    mismatch_path = mismatch_dir / "worker-pin.json"
    mismatch_path.write_text(json.dumps(mismatched_pin), encoding="utf-8")
    mismatch_path.chmod(0o444)
    mismatch_load = worker_identity.load_candidate_identity_pin(
        mismatch_path,
        source_root=release,
        runtime_root=protected_root,
        require_outside_runtime=True,
    )
    assert mismatch_load.status == worker_identity.PIN_LOADED
    _manifest_path, mismatched_boot = create_boot(
        mismatch_load, tmp_path / "mismatched-runtime/worker-identities"
    )
    assert mismatched_boot.identity_status == worker_identity.IDENTITY_MISMATCH
    assert mismatched_boot.candidate_pin_status == worker_identity.PIN_MISMATCHED
    assert "boot_pinned_candidate_tree_mismatch" in (
        mismatched_boot.identity_status_reasons
    )


# --- Worker entrypoint launch line -----------------------------------------


def test_entrypoint_launches_solo_pool_with_the_controlled_node_name():
    text = ENTRYPOINT.read_text(encoding="utf-8")
    launch = text[text.index("exec celery") :]
    assert "--pool=solo" in launch
    assert '--hostname="$CONTROLLED_WORKER_NODE_IDENTITY"' in launch
    assert (
        'CONTROLLED_WORKER_NODE_IDENTITY="$(value_of CONTROLLED_WORKER_NODE_IDENTITY)'
        '@$(value_of WORKER_INSTANCE_ID)"\nexport CONTROLLED_WORKER_NODE_IDENTITY'
    ) in text
    # The composed name is formed only after the exact base value is checked.
    assert text.index(
        "require_exact CONTROLLED_WORKER_NODE_IDENTITY orchestrator-worker-c2-c1"
    ) < text.index("export CONTROLLED_WORKER_NODE_IDENTITY")


def test_entrypoint_exec_argv_and_node_identity(tmp_path):
    _skip_if_host_exposes_privileged_socket()
    env = _make_contract_fixture(tmp_path)
    env.pop("WORKER_ENTRYPOINT_CHECK_ONLY")
    env["WORKER_ALLOW_DISPOSABLE_START"] = "1"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "celery"
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "NODE=$CONTROLLED_WORKER_NODE_IDENTITY" "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    fake_bin.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    out = _run_entrypoint(env, user=pwd.getpwnam("nobody"))
    assert out.returncode == 0, out.stderr
    node = f"orchestrator-worker-c2-c1@{env['WORKER_INSTANCE_ID']}"
    assert out.stdout.splitlines() == [
        f"NODE={node}",
        *_celery_argv(node)[:4],
        "--pool=solo",
        "--concurrency=1",
        "--loglevel=INFO",
        f"--hostname={node}",
    ]


# --- Separate broker credential --------------------------------------------


@pytest.mark.parametrize("isolation", ["disposable", "protected-product", ""])
def test_broker_password_applies_to_supported_product_modes(tmp_path, isolation):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "WORKER_ISOLATION_MODE": isolation,
        "CELERY_BROKER_URL": "redis://p43-c2-redis:6379/9",
        "CELERY_RESULT_BACKEND": "redis://p43-c2-redis:6379/10",
        "CELERY_BROKER_PASSWORD": "offline-test-only",
        "DATABASE_URL": f"sqlite:///{tmp_path}/orchestrator.db",
    }
    probe = (
        "from app.celery_app import celery_app as a\n"
        "c = a.connection_for_write()\n"
        "print(c.password, a.backend.connparams.get('password'), c.as_uri())\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    broker, backend, uri = out.stdout.split()
    expected = "offline-test-only"
    assert (broker, backend) == (expected, expected)
    assert "offline-test-only" not in uri


@pytest.mark.parametrize(
    (
        "isolation",
        "broker_url",
        "separate_password",
        "expected_host",
        "expected_db",
        "expected_username",
        "expected_password",
    ),
    [
        (
            "disposable",
            "redis://p43-c2-redis:6379/9",
            "disposable-password",
            "p43-c2-redis",
            9,
            None,
            "disposable-password",
        ),
        (
            "disposable",
            "redis://legacy-user:url-password@127.0.0.1:6379/11",
            None,
            "127.0.0.1",
            11,
            "legacy-user",
            "url-password",
        ),
        (
            "protected-product",
            "redis://127.0.0.1:6379/12",
            "protected-product-password",
            "127.0.0.1",
            12,
            None,
            "protected-product-password",
        ),
        (
            "",
            "redis://127.0.0.1:6379/13",
            "normal-product-password",
            "127.0.0.1",
            13,
            None,
            "normal-product-password",
        ),
    ],
)
def test_backend_slot_client_uses_celery_auth_contract(
    monkeypatch,
    isolation,
    broker_url,
    separate_password,
    expected_host,
    expected_db,
    expected_username,
    expected_password,
):
    """The sync capacity/reconciliation client shares Celery's auth contract."""
    import redis

    from app.services.agents import backend_concurrency

    captured = {}

    def client_factory(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(redis, "Redis", client_factory)
    monkeypatch.setenv("WORKER_ISOLATION_MODE", isolation)
    if separate_password is None:
        monkeypatch.delenv("CELERY_BROKER_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("CELERY_BROKER_PASSWORD", separate_password)
    monkeypatch.setattr(settings, "CELERY_BROKER_URL", broker_url)

    client = backend_concurrency.make_redis_client()

    assert client is not None
    assert captured["host"] == expected_host
    assert captured["db"] == expected_db
    assert captured.get("username") == expected_username
    assert captured["password"] == expected_password
