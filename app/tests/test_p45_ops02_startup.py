"""P45-OPS-02 isolated startup and provider-free admission contracts."""

import os
import socket
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
START = ROOT / "start.sh"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_start_admits_explicit_isolated_configuration(tmp_path):
    isolated_root = tmp_path / "isolated-runtime"
    env = {
        **os.environ,
        "ORCHESTRATOR_STARTUP_PROFILE": "isolated",
        "ORCHESTRATOR_ISOLATED_ROOT": str(isolated_root),
        "ORCHESTRATOR_ISOLATED_REDIS_PORT": str(_free_port()),
        "ORCHESTRATOR_ISOLATED_BACKEND_PORT": str(_free_port()),
        "ORCHESTRATOR_ISOLATED_FRONTEND_PORT": str(_free_port()),
    }
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; load_env; apply_startup_profile; '
            'validate_startup_config; printf "PROFILE=%s\\nQUEUE=%s\\nDB=%s\\nPID=%s\\n" '
            '"$STARTUP_PROFILE" "$CELERY_QUEUE_NAME" "$DATABASE_URL" "$PID_DIR"',
            "_",
            str(START),
        ],
        cwd=ROOT,
        env=env,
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


def test_startup_failure_cleanup_is_explicitly_owned_by_startup():
    source = START.read_text()
    assert "startup_failure_cleanup" in source
    assert "STARTED_SERVICES" in source
    assert (
        'if ! require_port_available "${BACKEND_HOST}" "${BACKEND_PORT}"; then'
        in source
    )
    assert 'if ! require_port_available 0.0.0.0 "${FRONTEND_PORT}"; then' in source
