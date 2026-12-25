"""Phase 32N-3 red/green contract for bounded operation-level repair."""

from __future__ import annotations

import copy
import hashlib
import json


from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.validation.validator import ValidatorService


TARGET = "pkg/current.py"
# The stale anchor drifts from the real file exactly the way Phase 32N-3C
# observed: the model dropped a blank line it could not recall.
STALE_OLD = "def value():\n    return 1\n"
CURRENT_OLD = "def value():\n\n    return 1\n"
REPLACEMENT_NEW = "def value():\n\n    return 2\n"
# The anchors Phase 32N-4 derives from CURRENT_OLD, smallest first.
MINIMAL_ANCHOR_ID = "anchor-1-1-1"
MINIMAL_ANCHOR_OLD = "    return 1"
MINIMAL_ANCHOR_NEW = "    return 2"


def _plan(old: str = STALE_OLD) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Update the existing value helper",
            "commands": [],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": TARGET,
                    "old": old,
                    "new": REPLACEMENT_NEW,
                }
            ],
            "verification": "python3 -m py_compile pkg/current.py",
            "rollback": None,
            "expected_files": [TARGET],
        },
        {
            "step_number": 2,
            "description": "Create an authorized companion file",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "pkg/new.py",
                    "content": "VALUE = 2\n",
                }
            ],
            "verification": "python3 -m py_compile pkg/new.py",
            "rollback": None,
            "expected_files": ["pkg/new.py"],
        },
    ]


def _repair_payload() -> str:
    return json.dumps(
        {
            "repairs": [
                {
                    "step_number": 1,
                    "operation_index": 1,
                    "anchor_id": MINIMAL_ANCHOR_ID,
                    "new": MINIMAL_ANCHOR_NEW,
                }
            ]
        }
    )


def _materialization(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "current.py").write_text(CURRENT_OLD, encoding="utf-8")
    return materialize_planner_source_context(
        tmp_path,
        expected_paths=[TARGET, "pkg/new.py"],
        task_description=(
            "Update pkg/current.py and create pkg/new.py with the requested value."
        ),
    )


def _finding(materialization, *, step_number=1, operation_index=1, path=TARGET):
    record = materialization.file_map()[path]
    return {
        "step_number": step_number,
        "operation_index": operation_index,
        "relative_path": path,
        "failure_code": "stale_old_text_absent_from_current_source",
        "visibility": "not_verified",
        "source_version_identity": record.version_identity,
    }


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def test_validator_preserves_structured_operation_identity(tmp_path):
    materialization = _materialization(tmp_path)
    plan = _plan()
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Update pkg/current.py and create pkg/new.py",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        source_materialization=materialization,
    )

    findings = verdict.details["source_operation_findings"]
    assert findings == [
        {
            "step_number": 1,
            "operation_index": 1,
            "relative_path": TARGET,
            "failure_code": "stale_old_text_absent_from_current_source",
            "visibility": "not_verified",
            "visible_text_verified": False,
            "full_file_same_version_verified": False,
            "source_version_identity": findings[0]["source_version_identity"],
        }
    ]


class _NoopAsyncContext:
    async def __aenter__(self):
        return {}

    async def __aexit__(self, exc_type, exc, traceback):
        return False
