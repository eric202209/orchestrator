"""Requested symbol observation at Completion (10K-c, P50-CORE-11).

The check used to reject a candidate when a Task-declared name was not a
top-level definition of a changed file. It is now an observation: it never
refuses a candidate, and a name absent from the changed files keeps it from
publishing unreviewed. P50-CORE-13: a class member is a definition, not an
unsettled name.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from app.services.orchestration.validation.completion_symbol_check import (
    observe_requested_symbols,
    unsettled_symbol_limitation,
)
from app.services.orchestration.validation.validator import ValidatorService

TASK = "Add add_category(category: str) -> list to lib"


def _write_py(tmp_path: Path, name: str, source: str) -> str:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return name


def _observe(tmp_path, files, task=TASK, **kwargs):
    return observe_requested_symbols(task, files, tmp_path, **kwargs)


def _validate(
    tmp_path: Path, changed_files: list[str], task: str = TASK, **overrides
) -> Any:
    return ValidatorService.validate_task_completion(
        project_dir=tmp_path,
        plan=[
            {
                "step_number": 1,
                "ops": [{"op": "write_file", "path": changed_files[0]}],
                "expected_files": changed_files[:1],
                "verification": "pytest",
            }
        ],
        task_prompt=task,
        title="",
        description="",
        relaxed_mode=False,
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": changed_files,
        },
        **{"execution_profile": "full_lifecycle", **overrides},
    )


def test_top_level_definition_is_observed(tmp_path):
    _write_py(tmp_path, "lib.py", "async def add_category(category): pass\n")
    result = _observe(tmp_path, ["lib.py"])
    assert result["applicable"] is True
    assert result["observed"] == ["add_category"]
    assert unsettled_symbol_limitation(result) is None


def test_absent_name_is_reported_with_its_scope(tmp_path):
    _write_py(tmp_path, "lib.py", "def other():\n    def add_category(): pass\n")
    result = _observe(tmp_path, ["lib.py"])
    assert result["not_observed"] == ["add_category"]
    assert result["scope"] == "reported_changed_python_files"
    assert "not found in the changed Python files: add_category" in (
        unsettled_symbol_limitation(result)
    )


def test_class_members_are_recorded_with_every_owner_and_not_held(tmp_path):
    _write_py(
        tmp_path,
        "lib.py",
        """
        class Catalog:
            def add_category(self, category): pass

        class Unrelated:
            def add_category(self, category): raise RuntimeError
        """,
    )
    result = _observe(tmp_path, ["lib.py"])
    assert result["observed"] == result["not_observed"] == []
    assert result["observed_as_member"] == {
        "add_category": ["Catalog.add_category", "Unrelated.add_category"]
    }
    assert unsettled_symbol_limitation(result) is None


def test_symbol_in_an_unchanged_file_is_not_called_missing(tmp_path):
    _write_py(tmp_path, "lib.py", "from core import add_category\n")
    _write_py(tmp_path, "core.py", "def add_category(category): pass\n")
    verdict = _validate(tmp_path, ["lib.py"])
    assert not any("symbol" in reason for reason in verdict.reasons)
    observation = verdict.details["requested_symbol_observation"]
    assert observation["not_observed"] == ["add_category"]


@pytest.mark.parametrize("content", [b"def )(: bad", b"\xff\xfe\x00", None])
def test_unreadable_source_is_recorded_as_unreadable(tmp_path, content):
    if content is not None:
        (tmp_path / "bad.py").write_bytes(content)
    result = _observe(tmp_path, ["bad.py"])
    assert result["applicable"] is True
    assert result["unreadable_files"] == ["bad.py"]
    assert result["not_observed"] == ["add_category"]


@pytest.mark.parametrize(
    ("files", "task", "kwargs"),
    [
        (["lib.py"], "Improve the parser and refactor helpers", {}),
        (["README.md"], TASK, {}),
        ([], TASK, {}),
        (["lib.py"], TASK, {"execution_profile": "review_only"}),
    ],
)
def test_not_applicable_cases(tmp_path, files, task, kwargs):
    _write_py(tmp_path, "lib.py", "def other(): pass\n")
    result = _observe(tmp_path, files, task, **kwargs)
    assert result["applicable"] is False
    assert unsettled_symbol_limitation(result) is None


@pytest.mark.parametrize(
    ("source", "held"),
    [
        ("def add_category(category): pass\n", False),
        ("def other(): pass\n", True),
        ("class Lib:\n    def add_category(self, category): pass\n", False),
    ],
    ids=["observed", "missing", "member"],
)
def test_observation_never_rejects_and_holds_only_unsettled_names(
    tmp_path, source, held
):
    _write_py(tmp_path, "lib.py", source)
    verdict = _validate(tmp_path, ["lib.py"])
    evidence = verdict.details["validation_evidence"]
    limitation = evidence["task_behavior_verification"]["limitation"] or ""

    assert not any("symbol" in reason for reason in verdict.reasons)
    assert "requested_symbol_missing" not in (
        verdict.details.get("validator_rule_ids") or []
    )
    assert ("requested names need review" in limitation) is held
    if held:
        assert evidence["verification_insufficient"] is True


def test_strict_severity_cannot_turn_an_unsettled_name_into_a_refusal(tmp_path):
    """Strict profiles escalate warnings, so the name must not be one."""

    verdicts = []
    for source in (
        "def add_category(category): pass\n",
        "class Lib:\n    def add_category(self, category): pass\n",
    ):
        _write_py(tmp_path, "lib.py", source)
        verdicts.append(_validate(tmp_path, ["lib.py"], validation_severity="high"))
    assert verdicts[0].status == verdicts[1].status
    assert verdicts[0].reasons == verdicts[1].reasons


def test_review_only_completion_is_unaffected(tmp_path):
    _write_py(tmp_path, "lib.py", "x = 1\n")
    verdict = _validate(tmp_path, ["lib.py"], execution_profile="review_only")
    assert verdict.details["requested_symbol_observation"]["applicable"] is False
