"""P47-OPTIMIZATION-01 — Planning Repair context and bounded source reading."""

from __future__ import annotations

import ast
import json

import pytest

from app.config import settings
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_OMITTED,
    materialize_planner_source_context,
    render_planner_source_materialization,
)
from app.services.project.source_imports import (
    _SourceSegments,
    render_source_stub_block,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

TASK = "Make add treat None as zero in pkg/core.py."


def _workspace(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/core.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "pkg/other.py").write_text("VALUE = 1\n")
    return tmp_path


def _plan():
    return [
        {
            "step_number": 1,
            "description": "Correct add",
            "commands": [],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": ["pkg/core.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "pkg/core.py",
                    "old": "return a - b",
                    "new": "return (a or 0) + (b or 0)",
                }
            ],
        }
    ]


@pytest.mark.parametrize(
    ("reason", "stated"),
    [
        ("POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE: Plan mutates pkg/core.py", True),
        ("POST_PLAN_GROUNDING_REJECTED: old text is not in pkg/core.py", True),
        # A repair of the Plan's shape keeps the pinned task-free prompt.
        ("Step 3: verification command is weak", False),
    ],
)
def test_grounding_repair_states_the_task(tmp_path, monkeypatch, reason, stated):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    prompt = PlannerService.build_planning_repair_prompt_with_metadata(
        TASK,
        json.dumps(_plan()),
        _workspace(tmp_path),
        rejection_reasons=[reason],
    ).prompt
    assert (f"Task objective (preserve): {TASK}" in prompt) is stated


def test_a_materialization_omission_reason_is_stated_once(tmp_path):
    from dataclasses import replace

    reason = "displaced_by_plan_target_evidence"
    root = _workspace(tmp_path)
    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        expected_paths=["pkg/core.py"],
        supporting_paths=["pkg/other.py"],
    )
    files = tuple(
        (
            replace(
                item,
                content=None,
                content_hash=None,
                status=SOURCE_STATUS_OMITTED,
                omission_reason=reason,
                spans=(),
            )
            if item.relative_path == "pkg/other.py"
            else item
        )
        for item in materialization.files
    )
    displaced = replace(
        materialization,
        files=files,
        region_report=(
            {
                "path": "pkg/other.py",
                "label": "earlier visible source",
                "region_lines": [1, 1],
                "status": "displaced",
                "reason": reason,
            },
        ),
    )
    text = render_planner_source_materialization(displaced, provider_safe=True)
    assert text.count("pkg/other.py") == 1
    assert f"displaced ({reason})" in text
    assert "### pkg/core.py" in text

    # Without the report entry the record itself still states the omission.
    unreported = replace(displaced, region_report=())
    text = render_planner_source_materialization(unreported, provider_safe=True)
    assert text.count("pkg/other.py") == 1
    assert "Related files whose source is not shown: pkg/other.py" in text


def test_placeholder_functions_are_not_presented_as_required_work(tmp_path):
    (tmp_path / "src/pkg").mkdir(parents=True)
    (tmp_path / "src/pkg/base.py").write_text(
        "class Base:\n    def run(self):\n        raise NotImplementedError\n"
    )
    block = render_source_stub_block(tmp_path)
    assert "src/pkg/base.py :: Base.run(self)" in block
    assert "must be implemented" not in block
    assert "Implement only those the Task requires" in block


@pytest.mark.parametrize(
    "source",
    [
        "a = f(1)\nb = (1,\n     2)\n",
        "x = 'é'; y = f('ü', 1)\n",
        "a = 1\r\nb = (1,\r\n     2)\r\n",
        "def f():\n\x0c\n    return g(1,\n             2)\n",
        "a = ' '; b = 2",
        "assert f(1) == 2",
    ],
)
def test_source_segments_equal_the_standard_library(source):
    segments = _SourceSegments(source)
    for node in ast.walk(ast.parse(source)):
        assert segments.get(node) == ast.get_source_segment(source, node)
