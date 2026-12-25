"""Phase 13B-E40 bounded Phase 7F changed-source context coverage."""

from __future__ import annotations


from app.services.orchestration.diagnostics.debug_feedback import DebugFeedbackEnvelope
from app.services.orchestration.phases.execution_loop import (
    _bounded_debug_repair_output_observability,
)


def _write(project_dir, relative_path: str, content: str) -> None:
    path = project_dir / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _envelope(project_dir, **overrides) -> DebugFeedbackEnvelope:
    values = {
        "task_execution_id": 40,
        "task_id": 40,
        "step_index": 3,
        "failure_phase": "execution",
        "failed_command": "python3 -m pytest -q",
        "workspace_path": str(project_dir),
        "failure_class": "pytest_failure",
    }
    values.update(overrides)
    return DebugFeedbackEnvelope(**values)


def test_phase7f_repair_output_observability_records_hash_and_changed_paths():
    metadata = _bounded_debug_repair_output_observability(
        '[{"repair_type":"ops_fix"}]',
        {
            "ops": [
                {"op": "write_file", "path": "src/pkg/store.py"},
                {"op": "replace_in_file", "path": "src/pkg/store.py"},
                {"op": "write_file", "path": "src/pkg/formatting.py"},
            ]
        },
    )

    assert len(metadata["repair_output_sha256"]) == 64
    assert metadata["repair_output_changed_paths"] == [
        "src/pkg/store.py",
        "src/pkg/formatting.py",
    ]
