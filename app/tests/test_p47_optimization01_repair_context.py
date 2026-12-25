"""P47-OPTIMIZATION-01 — Planning Repair context and bounded source reading."""

from __future__ import annotations

import ast

import pytest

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
    text = render_planner_source_materialization(displaced)
    assert text.count("pkg/other.py") == 1
    assert "### pkg/core.py" in text

    # Without the report entry the record itself still states the omission.
    unreported = replace(displaced, region_report=())
    text = render_planner_source_materialization(unreported)
    assert text.count("pkg/other.py") == 1
    assert "Files whose source is not shown: pkg/other.py" in text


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
