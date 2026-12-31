"""pytest runs as the Gateway asks for them when it needs every outcome."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from app.services.orchestration.execution import sandbox_gateway

_PLUGIN = sandbox_gateway._OUTCOME_PLUGIN


def run_with_outcomes(root: Path, arguments: list[str]) -> tuple[int, str]:
    """A real run in ``root``; the project folder itself stays unchanged."""

    source = Path(sandbox_gateway.__file__).with_name(f"{_PLUGIN}.py")
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / source.name).write_bytes(source.read_bytes())
        done = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider"]
            + [*sandbox_gateway._OUTCOME_OPTIONS, "-p", _PLUGIN, *arguments],
            cwd=root,
            env={**os.environ, "PYTHONPATH": f"{folder}{os.pathsep}{root}"},
            capture_output=True,
            text=True,
            check=False,
        )
    return done.returncode, f"{done.stdout}\n{done.stderr}"


def outcomes_line(
    passed: list[str] = (), failed: list[tuple[str, str]] = (), **others: list[str]
) -> str:
    """The line of a run with these results, without running it."""

    outcomes = {
        "passed": [[test] for test in passed],
        "failed": [[test, kind, ""] for test, kind in failed],
        "error": [],
        **{
            name: [[test] for test in others.get(name, ())]
            for name in ("skipped", "xfailed", "xpassed")
        },
    }
    data = base64.b64encode(zlib.compress(json.dumps(outcomes).encode())).decode()
    return f"\ntest-outcomes:{data}\n"
