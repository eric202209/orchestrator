"""P44-CORE-05 provider-free behavioral-repair intent regressions.

P44-EVAL-06 showed that an API-preservation sentence ("Do not change the public
function name or its import path.") matched the ``do_not_change`` non-behavioral
scope pattern.  The behavioral-repair contract stood down, and the production
Validator admitted a test-only Plan that asserted the defective output.

A preservation constraint limits how a repair is made.  It does not remove the
requirement to make the repair.  Legitimate non-behavioral scopes must still
suppress the contract.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from app.services.orchestration.phases.post_plan_source_grounding import (
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.behavioral_repair_contract import (
    BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE,
    evaluate_behavioral_repair_contract,
)
from app.services.orchestration.planning.read_only_discovery import (
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
)
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_EXISTING,
    materialize_planner_source_context,
)
from app.services.orchestration.validation.validator import ValidatorService

# ---------------------------------------------------------------------------
# A. Original confirmed failure (EVAL-04 clockfmt fixture, EVAL-05 Plan)
# ---------------------------------------------------------------------------

API_SENTENCE = " Do not change the public function name or its import path."
CLOCKFMT_TASK = (
    "Fix the real source defect in the duration formatting API: the public "
    'contract requires `format_duration(60)` to return exactly `"1m"`, while '
    "preserving the existing seconds-only, mixed-duration, and negative-input "
    "behavior. Add a focused regression test for the defect." + API_SENTENCE
)
CONTROL_TASK = CLOCKFMT_TASK.replace(API_SENTENCE, "")
TITLE = "Fix format_duration minute-only output"

FORMAT_SOURCE = (
    '"""Public duration formatting helpers."""\n\n\n'
    "def format_duration(total_seconds: int) -> str:\n"
    '    """Format a non-negative duration for the public text API."""\n\n'
    "    if total_seconds < 0:\n"
    '        raise ValueError("duration must be non-negative")\n'
    "    minutes, seconds = divmod(total_seconds, 60)\n"
    "    if minutes:\n"
    '        return f"{minutes}m {seconds}s"\n'
    '    return f"{seconds}s"\n'
)
TEST_SOURCE = (
    "from clockfmt.format import format_duration\n\n\n"
    "def test_formats_seconds_only():\n"
    '    assert format_duration(5) == "5s"\n\n\n'
    "def test_formats_mixed_duration():\n"
    '    assert format_duration(90) == "1m 30s"\n\n\n'
    "def test_rejects_negative_duration():\n"
    "    try:\n"
    "        format_duration(-1)\n"
    "    except ValueError:\n"
    "        pass\n"
    "    else:\n"
    '        raise AssertionError("negative durations must be rejected")\n'
)

# The P44-EVAL-05 accepted Plan (implementation fix + regression test).
CORRECT_PLAN = [
    {
        "step_number": 1,
        "description": "Inspect current test file to understand existing contract",
        "commands": ["cat tests/test_format.py"],
        "verification": "test -f tests/test_format.py",
        "rollback": None,
        "expected_files": [],
        "ops": [],
    },
    {
        "step_number": 2,
        "description": (
            "Fix format_duration to return '1m' when seconds is 0, and add "
            "regression test"
        ),
        "commands": [],
        "verification": "python -m py_compile clockfmt/format.py",
        "rollback": None,
        "expected_files": ["clockfmt/format.py", "tests/test_format.py"],
        "ops": [
            {
                "op": "replace_in_file",
                "path": "clockfmt/format.py",
                "old": (
                    "    if minutes:\n"
                    '        return f"{minutes}m {seconds}s"\n'
                    '    return f"{seconds}s"'
                ),
                "new": (
                    "    if minutes:\n"
                    "        if seconds:\n"
                    '            return f"{minutes}m {seconds}s"\n'
                    '        return f"{minutes}m"\n'
                    '    return f"{seconds}s"'
                ),
            },
            {
                "op": "append_file",
                "path": "tests/test_format.py",
                "content": (
                    "\n\ndef test_format_duration_exact_minute():\n"
                    '    """Regression test: format_duration(60) must return '
                    "'1m', not '1m 0s'.\"\"\"\n"
                    '    assert format_duration(60) == "1m"\n'
                ),
            },
        ],
    },
    {
        "step_number": 3,
        "description": "Run tests to verify fix and regression",
        "commands": ["python -m pytest -q tests/test_format.py"],
        "verification": "python -m pytest -q tests/test_format.py",
        "rollback": None,
        "expected_files": [],
        "ops": [],
    },
]

# Phase36 A2D shape: mutates only the test and asserts the defective value.
DEFECT_PRESERVING_PLAN = [
    {
        "step_number": 1,
        "description": "Add a regression test for minute formatting",
        "commands": [],
        "verification": "python -m pytest -q tests/test_format.py",
        "rollback": None,
        "expected_files": ["tests/test_format.py"],
        "ops": [
            {
                "op": "append_file",
                "path": "tests/test_format.py",
                "content": (
                    "\n\ndef test_formats_exact_minute():\n"
                    '    assert format_duration(60) == "1m 0s"\n'
                ),
            }
        ],
    }
]


def _seed_clockfmt(root: Path) -> Path:
    (root / "clockfmt").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "clockfmt" / "__init__.py").write_text(
        '"""Duration formatting fixture."""\n', encoding="utf-8"
    )
    (root / "clockfmt" / "format.py").write_text(FORMAT_SOURCE, encoding="utf-8")
    (root / "tests" / "test_format.py").write_text(TEST_SOURCE, encoding="utf-8")
    return root.resolve()


def _validate_clockfmt(root: Path, task: str, plan: list[dict]):
    """Discovery materialization -> post-Plan grounding -> production Validator."""

    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": "clockfmt/format.py"})
        ),
    )
    initial = materialize_observation_source_context(
        project_dir=root,
        prompt=task,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    grounding = ground_post_plan_source_materialization(
        copy.deepcopy(plan), project_dir=root, source_materialization=initial
    )
    assert grounding.failure_code is None
    return ValidatorService.validate_plan(
        copy.deepcopy(plan),
        output_text=json.dumps(plan),
        task_prompt=task,
        execution_profile="full_lifecycle",
        project_dir=root,
        title=TITLE,
        description=task,
        validation_severity="standard",
        source_materialization=grounding.materialization,
    )


def test_a1_original_clockfmt_task_requires_behavioral_repair(tmp_path):
    outcome = _validate_clockfmt(_seed_clockfmt(tmp_path), CLOCKFMT_TASK, CORRECT_PLAN)

    contract = outcome.details["behavioral_repair_contract"]
    assert contract["behavior_change_required"] is True
    assert contract["suppression_signals"] == []
    assert contract["preservation_constraint_signals"] == ["do_not_change"]
    assert contract["grounded_implementation_paths"] == ["clockfmt/format.py"]


@pytest.mark.parametrize(
    "task", [CLOCKFMT_TASK, CONTROL_TASK], ids=["original", "control"]
)
def test_a2_defect_preserving_test_only_plan_is_rejected(tmp_path, task):
    outcome = _validate_clockfmt(_seed_clockfmt(tmp_path), task, DEFECT_PRESERVING_PLAN)

    assert not outcome.accepted
    assert outcome.status == "repair_required"
    assert outcome.repairable
    assert BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE in (
        outcome.details.get("semantic_violation_codes") or []
    )
    contract = outcome.details["behavioral_repair_contract"]
    assert contract["failure_code"] == BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE
    assert contract["test_only_mutation_paths"] == ["tests/test_format.py"]


@pytest.mark.parametrize(
    "task", [CLOCKFMT_TASK, CONTROL_TASK], ids=["original", "control"]
)
def test_a3_correct_implementation_and_test_plan_remains_accepted(tmp_path, task):
    outcome = _validate_clockfmt(_seed_clockfmt(tmp_path), task, CORRECT_PLAN)

    assert outcome.accepted, outcome.reasons
    contract = outcome.details["behavioral_repair_contract"]
    assert contract["behavior_change_required"] is True
    assert contract["behavior_change_satisfied"] is True
    assert contract["failure_code"] is None


# ---------------------------------------------------------------------------
# Contract-level helpers
# ---------------------------------------------------------------------------

IMPL = "pkg/core.py"
TEST = "tests/test_core.py"
DOC = "docs/core.md"


class _Record:
    def __init__(self, relative_path: str):
        self.relative_path = relative_path
        self.status = SOURCE_STATUS_EXISTING


class _Materialization:
    files = (_Record(IMPL), _Record(TEST))


def _step(path: str) -> dict:
    return {
        "step_number": 1,
        "description": "write",
        "commands": [],
        "rollback": None,
        "verification": "python -m pytest -q",
        "expected_files": [path],
        "ops": [{"op": "append_file", "path": path, "content": "\nx = 1\n"}],
    }


def _verdict(task: str, path: str = TEST):
    return evaluate_behavioral_repair_contract(
        plan=[_step(path)],
        task_text=task,
        source_materialization=_Materialization(),
    )


REPAIR = "Fix the defect in parse_core so that empty input returns an empty list."

# ---------------------------------------------------------------------------
# B. Preservation constraints keep the repair requirement
# ---------------------------------------------------------------------------

PRESERVATION_TASKS = {
    "function_name_sentence": REPAIR + " Do not change the public function name.",
    "import_path_sentence": REPAIR + " Do not change the import path.",
    "public_api_sentence": REPAIR + " Do not modify the public API.",
    "signature_sentence": REPAIR + " Do not change the function signature.",
    "unaffected_behavior_sentence": (
        REPAIR + " Do not change unaffected input behavior."
    ),
    "unaffected_behavior_preserve": REPAIR + " Preserve unaffected input behavior.",
    "schema_same_clause": (
        "Fix the defect in parse_core without changing the database schema."
    ),
    "name_and_path_same_clause": (
        "Fix the defect in parse_core without changing its public name or "
        "import path."
    ),
    "interface_same_clause": (
        "Repair the broken parse_core result, but do not modify the CLI interface."
    ),
    "structure_sentence": REPAIR + " Do not change the package structure.",
    "backticked_module_path": (REPAIR + " Do not change the `pkg.core` module path."),
    "unrelated_behavior_same_clause": (
        "Fix the defect in parse_core without changing unrelated parser behavior."
    ),
}


@pytest.mark.parametrize("name", sorted(PRESERVATION_TASKS))
def test_b_preservation_constraint_keeps_behavioral_repair_required(name):
    verdict = _verdict(PRESERVATION_TASKS[name])

    assert verdict.suppression_signals == []
    assert verdict.behavior_change_required is True
    assert verdict.failure_code == BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE


@pytest.mark.parametrize("name", sorted(PRESERVATION_TASKS))
def test_b_preservation_constraint_with_implementation_change_passes(name):
    verdict = _verdict(PRESERVATION_TASKS[name], path=IMPL)

    assert verdict.behavior_change_required is True
    assert verdict.passed


# ---------------------------------------------------------------------------
# C. Legitimate non-behavioral tasks still suppress the contract
# ---------------------------------------------------------------------------

NON_BEHAVIORAL_TASKS = {
    "tests_only_impl_prohibited": (
        "Fix the missing coverage for parse_core. Do not modify the " "implementation."
    ),
    "tests_only_marker": "Fix the flaky coverage for parse_core; tests-only change.",
    "without_changing_source": (
        "Fix the missing coverage for parse_core without changing the source code."
    ),
    "docs_only": "Fix the typo in the parse_core guide. Documentation-only change.",
    "behavior_preserving_refactor": (
        "Refactor parse_core to fix the duplicated branches without changing its "
        "behavior."
    ),
    "formatting_only": ("Fix the formatting of parse_core. Do not change any logic."),
    "inspection_only": (
        "Inspect parse_core and report why the bug happens; do not change any " "files."
    ),
    "already_correct": (
        "Add regression tests for the parse_core fix; the behavior is already "
        "correct."
    ),
    "no_behavior_change": "Fix the test names for parse_core; no behavior change.",
    "mixed_name_and_implementation": (
        "Fix the coverage gap in parse_core. Do not change the function name or "
        "its implementation."
    ),
}


@pytest.mark.parametrize("name", sorted(NON_BEHAVIORAL_TASKS))
def test_c_legitimate_non_behavioral_task_still_suppresses(name):
    path = DOC if name == "docs_only" else TEST
    verdict = _verdict(NON_BEHAVIORAL_TASKS[name], path=path)

    assert verdict.suppression_signals
    assert verdict.behavior_change_required is False
    assert verdict.passed


# ---------------------------------------------------------------------------
# D. Mixed and ambiguous requirements do not invent repair intent
# ---------------------------------------------------------------------------


def test_d_quoted_example_is_not_repair_intent():
    verdict = _verdict(
        'Add a test asserting parse_core raises with the message "fix your '
        'input". Do not change the public function name.'
    )

    assert verdict.intent_signals == []
    assert verdict.behavior_change_required is False
    assert verdict.passed


def test_d_backticked_example_is_not_repair_intent():
    verdict = _verdict(
        "Add a test for the `--fix` and `wrong-mode` flags of parse_core. Do not "
        "change the CLI interface."
    )

    assert verdict.intent_signals == []
    assert verdict.passed


def test_d_hypothetical_future_repair_in_tests_only_task():
    verdict = _verdict(
        "Add a characterization test for parse_core; the bug will be fixed in a "
        "later task. Tests only. Do not change the function name."
    )

    assert "tests_only" in verdict.suppression_signals
    assert verdict.passed


def test_d_existing_bug_described_in_tests_only_task():
    verdict = _verdict(
        "parse_core has a known bug with empty input. Add a test that documents "
        "it without modifying the implementation or its import path."
    )

    assert verdict.suppression_signals == ["without_changing"]
    assert verdict.passed


def test_d_explicitly_prohibited_implementation_change():
    verdict = _verdict(
        "The parse_core output is wrong for empty input. Add a failing test that "
        "reproduces it. Do not touch the implementation."
    )

    assert verdict.suppression_signals == ["do_not_change"]
    assert verdict.passed


def test_d_any_non_preservation_occurrence_keeps_suppression():
    """A second, implementation-scoped clause still stands the contract down."""

    verdict = _verdict(
        REPAIR + " Do not change the function name. Do not change the source."
    )

    assert verdict.suppression_signals == ["do_not_change"]
    assert verdict.preservation_constraint_signals == ["do_not_change"]
    assert verdict.passed


def test_d_unknown_object_keeps_previous_suppression():
    verdict = _verdict(REPAIR + " Do not change `pkg/core.py`.")

    assert verdict.suppression_signals == ["do_not_change"]
    assert verdict.passed
