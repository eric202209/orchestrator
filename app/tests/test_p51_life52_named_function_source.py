"""A Task that names a function gets that function's source, within the bound."""

from __future__ import annotations

import pytest

from app.services.orchestration.planning import source_materialization as sm

pytestmark = pytest.mark.usefixtures("small_source_budget")

FILLER = "".join(
    f"def helper_{n}(value):\n    return value + {n}\n\n\n" for n in range(120)
)
TARGET = "def balance(rows, *, currency):\n    return sum(row.amount for row in rows)\n"
TASK = "balance() in ledger/core.py ignores refunds. Include them."


def _materialize(tmp_path, files, task=TASK):
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = sm.materialize_planner_source_context(
        tmp_path, task_description=task, supporting_paths=[*files]
    )
    assert result.materialized_source_bytes <= sm.MAX_SOURCE_CONTENT_TOTAL_CHARS
    files = result.file_map()
    assert all(
        record.included_source_bytes <= sm.MAX_SOURCE_CONTENT_PER_FILE_CHARS
        for record in files.values()
    )
    return files


def test_named_function_is_shown_and_never_becomes_a_replaceable_region(tmp_path):
    record = _materialize(tmp_path, {"ledger/core.py": FILLER + TARGET + FILLER})[
        "ledger/core.py"
    ]
    assert TARGET in record.content
    assert (record.target_hint, record.target_hint_type) == (
        "balance",
        sm.HINT_TYPE_SYMBOL,
    )


def test_function_larger_than_the_bound_is_shown_from_its_first_line(tmp_path):
    large = "def balance(rows):\n" + "    rows = list(rows)\n" * 400
    record = _materialize(tmp_path, {"ledger/core.py": FILLER + large})[
        "ledger/core.py"
    ]
    assert "def balance(rows):\n" in record.content


def test_ambiguous_name_is_not_guessed(tmp_path):
    twice = "class A:\n    def balance(self):\n        pass\n\n\n" + (
        "class B:\n    def balance(self):\n        pass\n"
    )
    record = _materialize(tmp_path, {"ledger/core.py": FILLER + twice})[
        "ledger/core.py"
    ]
    assert record.target_hint is None
