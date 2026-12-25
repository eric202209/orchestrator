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
        "network. There is no shell, no inspection and no installation, so "
        "`commands` stays []. The last step runs the tests this change is about, "
        "as its `verification`.\n"
        "All paths are relative to the project root, which is the current "
        "directory; never add the project's own name in front of them."
    )
