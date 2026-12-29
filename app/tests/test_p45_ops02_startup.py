"""P45-OPS-02 isolated startup and provider-free admission contracts."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
START = ROOT / "start.sh"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _test_env(**values):
    """Run startup probes without inheriting deployment-specific variables."""

    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    env.update(values)
    return env


@pytest.mark.parametrize("value", ["maybe", "enabled", "disabled", "", " true "])
def test_start_rejects_invalid_execution_enabled_before_side_effects(tmp_path, value):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; EXECUTION_ENABLED="$3"; load_env',
            "_",
            str(START),
            str(tmp_path),
            value,
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 78
    assert "EXECUTION_ENABLED" in result.stderr
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        ("TRUE", "true"),
        ("1", "true"),
        ("Y", "true"),
        ("false", "false"),
        ("0", "false"),
        ("n", "false"),
    ],
)
def test_start_uses_application_boolean_tokens(value, normalized, tmp_path):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; EXECUTION_ENABLED="$3"; load_env; printf "%s" "$EXECUTION_ENABLED"',
            "_",
            str(START),
            str(tmp_path),
            value,
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == normalized


def test_start_defaults_to_normal_product_runtime_and_isolates_legacy_queue(tmp_path):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; unset EXECUTION_ENABLED CELERY_QUEUE_NAME; '
            'load_env; apply_startup_profile; printf "%s %s" "$EXECUTION_ENABLED" "$CELERY_QUEUE_NAME"',
            "_",
            str(START),
            str(tmp_path),
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "true orchestrator-product"


def test_start_preserves_explicit_product_queue_configuration(tmp_path):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; load_env; apply_startup_profile; printf "%s" "$CELERY_QUEUE_NAME"',
            "_",
            str(START),
            str(tmp_path),
        ],
        cwd=ROOT,
        env=_test_env(CELERY_QUEUE_NAME="operator-selected-queue"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "operator-selected-queue"


def test_start_refusal_preserves_existing_logs(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    sentinel = "historical-startup-evidence\n"
    (log_dir / "backend.log").write_text(sentinel, encoding="utf-8")

    result = subprocess.run(
        [
            "bash",
            "-c",
            "\n".join(
                [
                    'source "$1"',
                    "set +e",
                    'PROJECT_ROOT="$2"',
                    'FRONTEND_DIR="$2/frontend"',
                    'VENV_DIR="$2/venv"',
                    'LOG_DIR="$2/logs"',
                    'PID_DIR="$2/run"',
                    'CHECKPOINT_DIR="$2/checkpoints"',
                    'DATABASE_DIR="$2"',
                    'WORKSPACE_ROOT="$2/workspace"',
                    'RUNTIME_ROOT="$2/runtime"',
                    "validate_startup_config() { return 0; }",
                    "owned_processes_running() { return 0; }",
                    "main",
                    "status=$?",
                    "printf 'STATUS=%s\\n' \"$status\"",
                    'printf \'LOG=%s\' "$(cat "$LOG_DIR/backend.log")"',
                    "exit 0",
                ]
            ),
            "_",
            str(START),
            str(tmp_path),
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "STATUS=1" in result.stdout
    assert "LOG=historical-startup-evidence" in result.stdout


def test_frontend_health_rejects_http_error_response(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *'/health'*) exit 0 ;;\n"
        "  *'-f'*) exit 22 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; set +e; sleep() { :; }; EXECUTION_ENABLED=false; BACKEND_PORT=18080; FRONTEND_PORT=13000; check_health; printf "STATUS=%s" "$?"',
            "_",
            str(START),
        ],
        cwd=ROOT,
        env=_test_env(PATH=f"{fake_bin}:{os.environ.get('PATH', '')}"),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.endswith("STATUS=1")


def test_isolated_runtime_identity_paths_are_not_world_writable(tmp_path):
    isolated_root = tmp_path / "isolated-runtime"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; ORCHESTRATOR_STARTUP_PROFILE=isolated; ORCHESTRATOR_ISOLATED_ROOT="$3"; load_env; apply_startup_profile; printf "ROOT=%s MARKER=%s" "$(stat -c %a "$ORCHESTRATOR_ISOLATED_ROOT")" "$(stat -c %a "$ORCHESTRATOR_ISOLATED_ROOT/.orchestrator-isolated-runtime")"',
            "_",
            str(START),
            str(tmp_path / "checkout"),
            str(isolated_root),
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "ROOT=700 MARKER=600"


def test_process_identity_record_failure_stops_before_service_readiness(tmp_path):
    marker = tmp_path / "readiness-called"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; set +e; PROJECT_ROOT="$2"; READINESS_MARKER="$3"; PID_DIR="$2/run"; mkdir -p "$PID_DIR"; process_helper() { return 42; }; normalize_runtime_ownership() { :; }; require_port_available() { :; }; curl() { : > "$READINESS_MARKER"; return 0; }; record_service_process() { return 42; }; FRONTEND_DIR="$2/frontend"; mkdir -p "$FRONTEND_DIR/node_modules/.bin"; printf "#!/bin/sh\\nexit 0\\n" > "$FRONTEND_DIR/node_modules/.bin/vite"; chmod +x "$FRONTEND_DIR/node_modules/.bin/vite"; LOG_DIR="$2/logs"; mkdir -p "$LOG_DIR"; sleep() { :; }; start_frontend; status=$?; printf "STATUS=%s" "$status"; test -e "$READINESS_MARKER" && printf " READINESS"; exit 0',
            "_",
            str(START),
            str(tmp_path),
            str(marker),
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.endswith("STATUS=1")
    assert "READINESS" not in result.stdout


def test_start_admits_explicit_isolated_configuration(tmp_path):
    isolated_root = tmp_path / "isolated-runtime"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; load_env; '
            'ORCHESTRATOR_STARTUP_PROFILE="$2"; '
            'ORCHESTRATOR_ISOLATED_ROOT="$3"; '
            'ORCHESTRATOR_ISOLATED_REDIS_PORT="$4"; '
            'ORCHESTRATOR_ISOLATED_BACKEND_PORT="$5"; '
            'ORCHESTRATOR_ISOLATED_FRONTEND_PORT="$6"; '
            "apply_startup_profile; "
            'validate_startup_config; printf "PROFILE=%s\\nQUEUE=%s\\nDB=%s\\nPID=%s\\n" '
            '"$STARTUP_PROFILE" "$CELERY_QUEUE_NAME" "$DATABASE_URL" "$PID_DIR"',
            "_",
            str(START),
            "isolated",
            str(isolated_root),
            str(_free_port()),
            str(_free_port()),
            str(_free_port()),
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROFILE=isolated" in result.stdout
    assert "QUEUE=orchestrator-isolated-" in result.stdout
    assert f"DB=sqlite:///{isolated_root}/database/orchestrator.db" in result.stdout
    assert f"PID={isolated_root}/run" in result.stdout


def test_normal_worker_is_pinned_to_configured_queue_and_identity():
    source = START.read_text()
    assert '--queues="${CELERY_QUEUE_NAME}"' in source
    assert '--hostname="${CELERY_WORKER_NODE_IDENTITY}"' in source
    assert 'local expected_worker_node="${CELERY_WORKER_NODE_IDENTITY}"' in source


def _run_canonical_validation(installation_root, workspace_root, queue_name):
    database_path = installation_root / "orchestrator.db"
    runtime_root = installation_root / "runtime"
    return subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; load_env; '
            'ORCHESTRATOR_STARTUP_PROFILE="canonical"; '
            "apply_startup_profile; "
            'EXECUTION_ENABLED="true"; '
            'DATABASE_URL="sqlite:///$2"; WORKSPACE_ROOT="$3"; '
            'RUNTIME_ROOT="$4"; CELERY_QUEUE_NAME="$5"; '
            "validate_startup_config",
            "_",
            str(START),
            str(database_path),
            str(workspace_root),
            str(runtime_root),
            queue_name,
        ],
        cwd=ROOT,
        env=_test_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_canonical_execution_accepts_valid_configured_queues(tmp_path):
    configurations = (
        (tmp_path / "installation-a", tmp_path / "projects-a", "celery"),
        (tmp_path / "installation-b", tmp_path / "projects-b", "test-queue-b"),
    )

    for installation_root, workspace_root, queue_name in configurations:
        result = _run_canonical_validation(
            installation_root, workspace_root, queue_name
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_canonical_execution_rejects_invalid_queue_names(tmp_path):
    result = _run_canonical_validation(
        tmp_path / "installation-invalid",
        tmp_path / "projects-invalid",
        "test queue",
    )

    assert result.returncode == 78
    assert "CELERY_QUEUE_NAME contains unsupported characters" in result.stderr


def test_legacy_dispatch_task_and_publisher_follow_configured_queue(monkeypatch):
    queue_name = "test-queue-routing"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from app.config import settings; "
                "from app.tasks.worker import receive_execution_task_dispatch; "
                f"assert settings.CELERY_QUEUE_NAME == '{queue_name}'; "
                "assert receive_execution_task_dispatch.queue == settings.CELERY_QUEUE_NAME"
            ),
        ],
        cwd=ROOT,
        env=_test_env(CELERY_QUEUE_NAME=queue_name, PYTHONPATH=str(ROOT)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    from app import celery_app as celery_module
    from app.config import settings
    from app.services.execution.execution_task_dispatch_service import (
        ExecutionTaskDispatchService,
    )

    calls = []
    monkeypatch.setattr(settings, "CELERY_QUEUE_NAME", queue_name)
    monkeypatch.setattr(
        celery_module.celery_app,
        "send_task",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    ExecutionTaskDispatchService._publish_to_celery(
        "broker-id",
        {"payload": True},
        "app.tasks.worker.receive_execution_task_dispatch",
    )

    assert calls == [
        (
            ("app.tasks.worker.receive_execution_task_dispatch",),
            {
                "args": [{"payload": True}],
                "task_id": "broker-id",
                "queue": queue_name,
            },
        )
    ]


def test_database_initialization_uses_configured_database_path():
    source = START.read_text()
    database = source[
        source.index("ensure_database()") : source.index(
            "verify_isolated_database_boundary()"
        )
    ]
    assert 'local database_path="${DATABASE_URL#sqlite:///}"' in database
    assert 'if [ ! -f "${database_path}" ]; then' in database


def test_provider_free_isolated_mode_rejects_execution_delivery(monkeypatch):
    import app.celery_app as celery_module

    monkeypatch.setenv("ORCHESTRATOR_PROVIDER_FREE_MODE", "1")
    with pytest.raises(celery_module.WorkerBoundaryViolation):
        celery_module._validate_provider_free_task(
            "app.tasks.worker.execute_orchestration_task"
        )


def test_health_treats_enabled_test_backend_as_admitted(monkeypatch):
    from app.services.observability import health

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return None

    class _Redis:
        def ping(self):
            return True

    monkeypatch.setattr(health.engine, "connect", lambda: _Connection())
    monkeypatch.setattr(health, "get_pool_status", lambda: {})
    monkeypatch.setattr("redis.Redis", lambda **_kwargs: _Redis())
    monkeypatch.setattr(health.settings, "ENABLE_TEST_RUNTIME_BACKENDS", True)
    monkeypatch.setattr(health.settings, "AGENT_BACKEND", "stub_success")

    payload, status_code = health.health_payload()

    assert status_code == 200
    assert payload["status"] == "healthy"
    assert payload["checks"]["backend"] == "ok"
    assert payload["details"]["backend"]["name"] == "stub_success"


def test_health_reports_missing_generated_code_containment_without_hiding_control_plane(
    monkeypatch,
):
    from app.services.observability import health

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return None

    class _Redis:
        def ping(self):
            return True

    monkeypatch.setattr(health.engine, "connect", lambda: _Connection())
    monkeypatch.setattr(health, "get_pool_status", lambda: {})
    monkeypatch.setattr("redis.Redis", lambda **_kwargs: _Redis())
    monkeypatch.setattr(health.settings, "ENABLE_TEST_RUNTIME_BACKENDS", True)
    monkeypatch.setattr(health.settings, "AGENT_BACKEND", "stub_success")
    monkeypatch.setattr(health.settings, "EXECUTION_ENABLED", True)
    for name in (
        "WORKER_ENVIRONMENT",
        "WORKER_ISOLATION_MODE",
        "WORKER_BRIDGE_MODE",
        "C2_PROTECTED_PRODUCT_EXECUTION_ADMISSION",
        "CONTROLLED_WORKER_IDENTITY_REQUIRED",
    ):
        monkeypatch.delenv(name, raising=False)

    payload, status_code = health.health_payload()

    assert status_code == 200
    capability = payload["details"]["capabilities"]["generated_code_execution"]
    assert capability["status"] == "unavailable"
    assert capability["reason"] == "protected_execution_boundary_unavailable"
    assert "sandbox as described in SETUP.md" in capability["action"]


def test_startup_failure_cleanup_is_explicitly_owned_by_startup():
    source = START.read_text()
    assert "startup_failure_cleanup" in source
    assert "STARTED_SERVICES" in source
    assert (
        'if ! require_port_available "${BACKEND_HOST}" "${BACKEND_PORT}"; then'
        in source
    )
    assert 'if ! require_port_available 0.0.0.0 "${FRONTEND_PORT}"; then' in source


def test_start_with_the_unchanged_example_configuration_reaches_its_end(tmp_path):
    """The services are stubbed; an unset optional setting must not stop the script."""

    (tmp_path / ".env").write_text((ROOT / ".env.example").read_text())
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; validate_startup_config() { :; }; '
            "owned_processes_running() { return 1; }; prepare_logs() { :; }; "
            "require_runtime_dependencies() { :; }; start_topology() { :; }; main",
            "_",
            str(START),
            str(tmp_path),
        ],
        cwd=ROOT,
        env=_test_env(HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Redis: redis://localhost:6379/0" in result.stdout
    assert "./stop_all.sh" in result.stdout
