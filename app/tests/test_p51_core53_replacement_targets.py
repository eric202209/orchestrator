"""P51-CORE-53: which located text can be edited, and who may say where it is."""

from __future__ import annotations

import pytest

from app.services.orchestration.planning.semantic_target_inventory import (
    eligible_replacement_paths,
    provider_selector_problems,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)

PATH = "app/pages.py"
CALL = "def run(query):\n    return paginate()\n"


def _source(root, text: str, *, path: str = PATH, expected: bool = True):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return materialize_planner_source_context(
        root,
        task_description=(
            f"Replace the exact call `paginate()` in {path}."
            if expected
            else "Replace the exact call `paginate()`."
        ),
        expected_paths=[path] if expected else [],
        supporting_paths=[] if expected else [path],
    )


@pytest.mark.parametrize(
    "text",
    [CALL, "value = (paginate())\n", 'value = "paginate()"\n', "é = paginate()\r\n"],
)
def test_code_that_occurs_once_can_be_edited(tmp_path, text):
    assert eligible_replacement_paths(_source(tmp_path, text)) == {PATH}


@pytest.mark.parametrize(
    "text",
    [
        '"""Pages use paginate()."""\n',
        'def run():\n    """Call paginate()."""\n',
        "# Call paginate().\n",
        "a = paginate()\nb = paginate()\n",
        "a = 1\n",
    ],
)
def test_prose_and_ambiguous_text_cannot(tmp_path, text):
    assert eligible_replacement_paths(_source(tmp_path, text)) == set()


def test_documentation_files_cannot(tmp_path):
    source = _source(tmp_path, "This mentions paginate().\n", path="README.md")
    assert eligible_replacement_paths(source) == set()


def test_a_supporting_file_a_changed_file_and_a_link_cannot(tmp_path):
    assert eligible_replacement_paths(_source(tmp_path, CALL, expected=False)) == set()

    source = _source(tmp_path, CALL)
    (tmp_path / PATH).write_text("# new\n" + CALL, encoding="utf-8")
    assert eligible_replacement_paths(source) == set()

    source = _source(tmp_path, CALL)
    (tmp_path / PATH).rename(tmp_path / "real.py")
    (tmp_path / PATH).symlink_to(tmp_path / "real.py")
    assert eligible_replacement_paths(source) == set()


def _plan(**operation):
    return [{"ops": [{"op": "replace_in_file", "path": PATH, "new": "x", **operation}]}]


@pytest.mark.parametrize(
    "claim",
    [
        {"target_id": "tgt_1"},
        {"old": "y", "target_id": "tgt_1"},
        {"selector": {"start_byte": 0, "end_byte": 4}},
        {"old": "y", "start_byte": 0},
        {"old": "y", "extra": [{"expected_source_version": "v"}]},
    ],
)
def test_an_answer_cannot_say_where_an_edit_applies(claim):
    (problem,) = provider_selector_problems(_plan(**claim))
    assert PATH in problem and "`old`" in problem


def test_an_edit_that_names_its_text_is_fine():
    assert provider_selector_problems(_plan(old="y")) == []
    assert provider_selector_problems([{"ops": None}, "text"]) == []
