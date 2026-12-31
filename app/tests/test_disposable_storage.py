"""The storage guard for checks outside pytest, in a process of its own."""

import os
import subprocess
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
START = (
    "import sys\n"
    "from scripts.verification.disposable_storage import use_disposable_storage\n"
)


def _run(code: str, *arguments: object) -> subprocess.CompletedProcess:
    # The surroundings name other storage, as a live installation's do.
    elsewhere = {
        "DATABASE_URL": "sqlite:////nowhere/live.db",
        "RUNTIME_ROOT": "/nowhere/runtime",
        "HOST_WORKSPACE_ROOT": "/nowhere/projects",
    }
    return subprocess.run(
        [sys.executable, "-c", START + code, *map(str, arguments)],
        cwd=CHECKOUT,
        env={**os.environ, **elsewhere, "PYTHONPATH": "."},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_every_storage_root_moves_into_the_folder(tmp_path):
    result = _run(
        "use_disposable_storage(sys.argv[1])\n"
        "from app.config import settings\n"
        "from app.database import engine\n"
        "from app.services.workspace.system_settings import *\n"
        "print(engine.url.database, settings.CHECKPOINT_DIR,\n"
        "      get_effective_runtime_root(), get_effective_workspace_root())\n",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    paths = result.stdout.split()
    assert len(paths) == 4
    assert all(path.startswith(f"{tmp_path}/") for path in paths)


def test_a_folder_that_is_not_disposable_stops_the_check(tmp_path):
    used = tmp_path / "used"
    used.mkdir()
    (used / "file").touch()
    for folder in (tmp_path / "missing", used, CHECKOUT, CHECKOUT / "app"):
        result = _run("use_disposable_storage(sys.argv[1])", folder)
        assert result.returncode == 1
        assert "DisposableStorageError" in result.stderr


def test_a_late_call_stops_the_check(tmp_path):
    result = _run("import app.config\nuse_disposable_storage(sys.argv[1])\n", tmp_path)
    assert "Call this before importing from app" in result.stderr
