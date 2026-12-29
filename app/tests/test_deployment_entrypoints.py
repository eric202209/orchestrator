"""Regression tests for deployment entrypoint scripts."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _clean_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    return env


def test_knowledge_ingest_script_help_imports_from_unrelated_cwd(tmp_path):
    script = REPO_ROOT / "scripts" / "planning_and_knowledge" / "ingest_knowledge.py"
    env = _clean_subprocess_env()

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import runpy, sys; "
                f"ns = runpy.run_path({str(script)!r}); "
                "assert str(ns['REPO_ROOT']) in sys.path; "
                "import app.config; "
                "print(ns['REPO_ROOT'])"
            ),
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == str(REPO_ROOT)

    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Ingest knowledge documents" in result.stdout
    assert "--source-dir" in result.stdout
    assert "--qdrant-url" in result.stdout


def test_api_entrypoint_defers_qdrant_sdk_until_knowledge_use():
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import app.main; "
                "assert 'qdrant_client' not in sys.modules; "
                "assert 'app.services.knowledge.knowledge_service' not in sys.modules"
            ),
        ],
        cwd=REPO_ROOT,
        env=_clean_subprocess_env(),
        text=True,
        capture_output=True,
        check=False,
    )

    assert probe.returncode == 0, probe.stderr


def _start_qdrant(tmp_path, *, configured_url, qdrant_port, binary):
    """Run only start_qdrant with a stub binary that never serves."""

    script = """
source ./start.sh
set +e
PROJECT_ROOT="$1"; LOG_DIR="$1"; PID_DIR="$1"
QDRANT_HOME="$1"; QDRANT_BIN_DIR="$1/bin"; QDRANT_DATA_DIR="$1/data"
QDRANT_URL="$2"; QDRANT_PORT="$3"
mkdir -p "$QDRANT_BIN_DIR"
if [ "$4" = yes ]; then
    printf '#!/bin/sh\\nexit 0\\n' > "$QDRANT_BIN_DIR/qdrant"
    chmod +x "$QDRANT_BIN_DIR/qdrant"
fi
require_port_available() { echo PORT_ADMISSION; return 1; }
start_qdrant
echo "STATUS=$?"
"""
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "bash",
            str(tmp_path),
            configured_url,
            str(qdrant_port),
            "yes" if binary else "no",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_native_start_skips_qdrant_port_admission_when_binary_is_absent(tmp_path):
    port = _closed_port()
    output = _start_qdrant(
        tmp_path,
        configured_url=f"http://localhost:{port}",
        qdrant_port=port,
        binary=False,
    )

    assert "knowledge layer unavailable" in output
    assert "PORT_ADMISSION" not in output
    assert "STATUS=0" in output


def test_native_start_uses_a_configured_qdrant_that_already_answers(tmp_path):
    class Healthy(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Healthy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        output = _start_qdrant(
            tmp_path,
            configured_url=f"http://127.0.0.1:{server.server_port}/",
            qdrant_port=server.server_port,
            binary=True,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert "Configured Qdrant is responding" in output
    assert "PORT_ADMISSION" not in output
    assert "STATUS=0" in output


def test_native_start_does_not_start_a_local_qdrant_for_another_endpoint(tmp_path):
    output = _start_qdrant(
        tmp_path,
        configured_url=f"http://localhost:{_closed_port()}",
        qdrant_port=6333,
        binary=True,
    )

    assert "is not started here" in output
    assert "PORT_ADMISSION" not in output
    assert "STATUS=0" in output


def test_native_start_still_refuses_a_foreign_service_on_the_qdrant_port(tmp_path):
    port = _closed_port()
    output = _start_qdrant(
        tmp_path,
        configured_url=f"http://localhost:{port}",
        qdrant_port=port,
        binary=True,
    )

    assert "PORT_ADMISSION" in output
    assert "STATUS=1" in output


def test_readiness_wait_ends_when_the_process_exits():
    result = subprocess.run(
        [
            "bash",
            "-c",
            "source ./start.sh; set +e; "
            "true & pid=$!; wait $pid; wait_until_ready $pid true; echo DEAD=$?; "
            "wait_until_ready $$ true; echo LIVE=$?",
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )

    assert result.stdout.split() == ["DEAD=1", "LIVE=0"], result.stderr


def test_windows_compose_shares_state_and_does_not_require_qdrant():
    compose = yaml.safe_load(
        (REPO_ROOT / "docker-compose.windows.yml").read_text(encoding="utf-8")
    )
    api, worker = (
        compose["services"][name] for name in ("orchestrator", "celery_worker")
    )

    assert "qdrant" not in api["depends_on"]
    for key in ("environment", "volumes", "depends_on", "env_file"):
        assert api[key] == worker[key]
    # Pending Change Sets must be visible to both and outlive the containers.
    assert "./data:/app/data" in api["volumes"]
    assert "RUNTIME_ROOT=${RUNTIME_ROOT:-/app/data/runtime}" in api["environment"]
    # A container has its own /tmp, so the default path would count separately.
    lock = "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK="
    assert any(entry.startswith(f"{lock}/app/data/") for entry in api["environment"])
    # Without a password, only this machine may reach them.
    for name in ("redis", "qdrant"):
        ports = compose["services"][name]["ports"]
        assert all(port.startswith("127.0.0.1:") for port in ports)
    # Nothing else runs the periodic recovery of interrupted work.
    assert " --beat " in worker["command"]


def test_wsl_launcher_contract():
    result = subprocess.run(
        ["./wsl-start.sh", "--ollama", "--help"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    for option in (
        "--build",
        "--force-recreate",
        "--backend-only",
        "--skip-ollama",
        "--start-ollama",
        "--ingest-knowledge",
    ):
        assert option in result.stdout
