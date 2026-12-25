"""PHASE34-P1 — existing-file mutation contract expressibility.

GX1 produced a functionally correct plan that the validator rejected with
``existing_file_write_requires_explicit_replace_authorization``. LWA1 moves
whole-file intent to the structured ``write_file`` operation while retaining
the existing prompt guidance and independent source/path authority checks.
These tests pin the guidance to the prompts that can act on it and the bounded
validator semantics.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.validation.validator import ValidatorService

AUTHORIZATION_CODE = "existing_file_write_requires_explicit_replace_authorization"
TASK = "Change greet() in greeter.py so it strips whitespace from name."
ORIGINAL = 'def greet(name):\n    return "Hello, " + name\n'
UPDATED = 'def greet(name):\n    return "Hello, " + name.strip()\n'
VERIFY = "python -m pytest -q test_greeter.py"


def _project(tmp_path: Path) -> Path:
    (tmp_path / "greeter.py").write_text(ORIGINAL)
    (tmp_path / "test_greeter.py").write_text(
        "from greeter import greet\n\n\ndef test_greet():\n"
        '    assert greet("world") == "Hello, world"\n'
    )
    return tmp_path


def _materialization(project_dir: Path, *, expected=("greeter.py",), create=()):
    return materialize_planner_source_context(
        project_dir,
        task_description=TASK,
        expected_paths=list(expected),
        creation_authorized_paths=list(create),
    )


def _plan(description: str, ops: list[dict], expected_files: list[str]):
    return [
        {
            "step_number": 1,
            "description": description,
            "commands": [],
            "verification": VERIFY,
            "rollback": None,
            "expected_files": list(expected_files),
            "ops": ops,
        },
        {
            "step_number": 2,
            "description": "Run the focused test",
            "commands": [VERIFY],
            "verification": VERIFY,
            "rollback": None,
            "expected_files": [],
            "ops": [],
        },
    ]


def _validate(project_dir: Path, plan, *, expected=("greeter.py",), create=()):
    return ValidatorService().validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=project_dir,
        source_materialization=_materialization(
            project_dir, expected=expected, create=create
        ),
    )


# ---- validator authority semantics remain bounded -------------------------


def test_new_file_creation_still_validates(tmp_path):
    project_dir = _project(tmp_path)
    outcome = _validate(
        project_dir,
        _plan(
            "Create notes.md with project notes",
            [{"op": "write_file", "path": "notes.md", "content": "# Notes\n"}],
            ["notes.md"],
        ),
        expected=("notes.md",),
        create=("notes.md",),
    )
    assert outcome.status == "accepted"


def test_structured_write_to_grounded_existing_file_is_accepted(tmp_path):
    project_dir = _project(tmp_path)
    outcome = _validate(
        project_dir,
        _plan(
            "Update greeter.py to strip whitespace from name",
            [{"op": "write_file", "path": "greeter.py", "content": UPDATED}],
            ["greeter.py"],
        ),
    )
    assert outcome.status == "accepted"
    assert not any(AUTHORIZATION_CODE in reason for reason in outcome.reasons)


def test_explicit_whole_file_replacement_validates(tmp_path):
    project_dir = _project(tmp_path)
    outcome = _validate(
        project_dir,
        _plan(
            "Rewrite greeter.py to strip whitespace from name",
            [{"op": "write_file", "path": "greeter.py", "content": UPDATED}],
            ["greeter.py"],
        ),
    )
    assert outcome.status == "accepted"


def test_grounded_replace_in_file_validates(tmp_path):
    project_dir = _project(tmp_path)
    outcome = _validate(
        project_dir,
        _plan(
            "Update greeter.py to strip whitespace from name",
            [
                {
                    "op": "replace_in_file",
                    "path": "greeter.py",
                    "old": 'return "Hello, " + name',
                    "new": 'return "Hello, " + name.strip()',
                }
            ],
            ["greeter.py"],
        ),
    )
    assert outcome.status == "accepted"


def test_stale_replace_old_text_is_still_rejected(tmp_path):
    project_dir = _project(tmp_path)
    outcome = _validate(
        project_dir,
        _plan(
            "Update greeter.py to strip whitespace from name",
            [
                {
                    "op": "replace_in_file",
                    "path": "greeter.py",
                    "old": 'return "Howdy, " + name',
                    "new": 'return "Hello, " + name.strip()',
                }
            ],
            ["greeter.py"],
        ),
    )
    assert outcome.status == "repair_required"
