"""Regression tests for deployment entrypoint scripts."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path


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


def test_native_start_skips_qdrant_port_admission_when_binary_is_absent(tmp_path):
    script = """
source ./start.sh
QDRANT_HOME="$1"
QDRANT_BIN_DIR="$QDRANT_HOME/bin"
QDRANT_DATA_DIR="$QDRANT_HOME/data"
QDRANT_SNAPSHOTS_DIR="$QDRANT_HOME/snapshots"
QDRANT_PORT=6333
mkdir -p "$QDRANT_BIN_DIR"
require_port_available() { return 1; }
start_qdrant
"""
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(tmp_path)],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "knowledge layer unavailable" in result.stdout


def test_windows_compose_does_not_make_qdrant_a_service_prerequisite():
    compose = (REPO_ROOT / "docker-compose.windows.yml").read_text(encoding="utf-8")

    for service in ("orchestrator", "celery_worker"):
        start = compose.index(f"  {service}:")
        block_end = compose.index("\n    volumes:", start)
        block = compose[start:block_end]
        depends_on = block.split("depends_on:", 1)[1].split("\n    ", 1)[0]
        assert "qdrant" not in depends_on


def test_wsl_ollama_launcher_contract():
    launcher = REPO_ROOT / "scripts" / "wsl-ollama-start.sh"

    assert launcher.exists()
    assert launcher.stat().st_mode & stat.S_IXUSR

    for script_name in ("wsl-start.sh", "scripts/wsl-ollama-start.sh"):
        result = subprocess.run(
            ["bash", "-n", script_name],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    result = subprocess.run(
        ["./wsl-start.sh", "--ollama", "--help"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "--build" in result.stdout
    assert "--force-recreate" in result.stdout
    assert "--backend-only" in result.stdout
    assert "--skip-ollama" in result.stdout
    assert "--start-ollama" in result.stdout
    assert "--ingest-knowledge" in result.stdout
