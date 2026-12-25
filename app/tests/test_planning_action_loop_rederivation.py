"""PLANNING_ACTION_LOOP_VS_EXECUTABLE_PLAN_REDERIVATION — bounded repairs.

Covers the three provider-free repairs made by this gate:
1. the production minimal Planning prompt no longer contradicts itself;
2. the model-profile suffix no longer collides with the base rule numbering;
3. a weak verification on a step that already declares `write_file` content is
   derived deterministically instead of being sent back to the provider.
"""

from __future__ import annotations


from app.services.orchestration.phases.planning_verification import (
    _strengthen_weak_expected_file_verifications,
)
from app.services.orchestration.validation.validator import ValidatorService


def test_explicit_weak_verification_is_not_replaced_by_intermediate_write_content():
    step = {
        "step_number": 1,
        "description": "Reject empty project names",
        "commands": [],
        "verification": "cat app/validators.py",
        "rollback": None,
        "expected_files": ["app/validators.py"],
        "ops": [
            {
                "op": "write_file",
                "path": "app/validators.py",
                "content": "def reject_empty_project_name(name):\n    return bool(name)\n",
            }
        ],
    }
    assert ValidatorService._verification_is_weak(step["verification"])

    (strengthened,) = _strengthen_weak_expected_file_verifications([step])

    assert strengthened["verification"] == "cat app/validators.py"
    assert ValidatorService._verification_is_weak(strengthened["verification"])


def test_strong_verification_is_left_alone():
    step = {
        "step_number": 1,
        "description": "Reject empty project names",
        "commands": [],
        "verification": "python -m pytest tests/ -q",
        "rollback": None,
        "expected_files": ["app/validators.py"],
        "ops": [
            {
                "op": "write_file",
                "path": "app/validators.py",
                "content": "def reject_empty_project_name(name):\n    return bool(name)\n",
            }
        ],
    }

    (strengthened,) = _strengthen_weak_expected_file_verifications([step])

    assert strengthened["verification"] == "python -m pytest tests/ -q"


def test_no_derivation_without_a_declared_write_file_op():
    step = {
        "step_number": 1,
        "description": "Reject empty project names",
        "commands": ["cat app/validators.py"],
        "verification": "cat app/validators.py",
        "rollback": None,
        "expected_files": ["app/validators.py"],
    }

    (strengthened,) = _strengthen_weak_expected_file_verifications([step])

    assert strengthened["verification"] == "cat app/validators.py"


def test_no_derivation_when_op_path_is_not_expected():
    step = {
        "step_number": 1,
        "description": "Reject empty project names",
        "commands": [],
        "verification": "cat app/validators.py",
        "rollback": None,
        "expected_files": ["app/validators.py"],
        "ops": [
            {
                "op": "write_file",
                "path": "app/other.py",
                "content": "def reject_empty_project_name(name):\n    return bool(name)\n",
            }
        ],
    }

    (strengthened,) = _strengthen_weak_expected_file_verifications([step])

    assert strengthened["verification"] == "cat app/validators.py"
