"""What can run on the contained route, in the words every request uses."""

from __future__ import annotations

EXECUTION_CONTRACT_HEADING = "## EXECUTION CAPABILITY CONTRACT"


def contained_route() -> bool:
    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_c2_mode_enabled,
    )

    return sandbox_c2_mode_enabled()


def render_contained_execution_contract() -> str:
    return (
        f"{EXECUTION_CONTRACT_HEADING}\n"
        "Files change only through `ops`. The only command that can run is "
        "`python -m pytest` on test files or directories of this project, without "
        "network. There is no shell, no inspection and no installation. The test "
        "files your steps change or create are run for you after the last step; do "
        "not add a step for that. When the Task asks for other tests to be run, or "
        "the Plan changes no test file, end with a step that names those tests: "
        '{"description": ..., "verification": "python -m pytest tests/test_x.py"}.\n'
        "All paths are relative to the project root, which is the current "
        "directory; never add the project's own name in front of them."
    )
