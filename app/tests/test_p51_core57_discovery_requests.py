"""Discovery asks the model only for source that the product cannot settle itself."""

import json

import pytest

from app.tests.test_p47_acquisition07_bounded_recovery import (
    _prepare_with_provider,
    _write,
)

SHORT = "def resolve(doc):\n    return doc\n"
LONG = SHORT + "".join(f"\n\ndef part_{n}(doc):\n    return {n}\n" for n in range(900))
LONG_TESTS = "from pkg.core import resolve\n" + "".join(
    f"\n\ndef test_{n}():\n    assert resolve({n}) == {n}\n" for n in range(900)
)
SEARCH = json.dumps(
    {"action": "search_text", "query": "def part_777", "paths": ["pkg/core.py"]}
)


def _shown(ctx, path):
    return ctx.planner_source_materialization.file_map()[path]


@pytest.mark.parametrize(
    "tests, task",
    [
        (
            LONG_TESTS,
            "Correct resolve in pkg/core.py and add tests to tests/test_a.py.",
        ),
        (None, "Correct resolve in pkg/core.py and create tests/test_a.py with tests."),
    ],
    ids=["long existing test file", "new test file"],
)
def test_completely_shown_source_needs_no_request(tmp_path, tests, task):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/core.py", SHORT)
    if tests:
        _write(tmp_path, "tests/test_a.py", tests)
    ctx, planner = _prepare_with_provider(tmp_path, [], task)
    assert planner.calls == 0
    assert _shown(ctx, "pkg/core.py").content == SHORT
    if tests:
        assert _shown(ctx, "tests/test_a.py").truncated


@pytest.mark.parametrize("source, requests", [(SHORT, 0), (LONG, 1)])
def test_a_named_file_in_the_project_root_is_read_without_asking(
    tmp_path, source, requests
):
    _write(tmp_path, "core.py", source)
    ctx, planner = _prepare_with_provider(
        tmp_path,
        [SEARCH.replace("pkg/", "")],
        "Add a function remove(doc) to core.py and describe it in README.md.",
    )
    assert planner.calls == requests
    assert "def resolve(doc)" in _shown(ctx, "core.py").content
    assert not _shown(ctx, "core.py").expected


def test_an_import_that_is_not_shown_still_gets_its_request(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/api.py", "from pkg.core import resolve\n\n\n" + SHORT)
    _write(tmp_path, "pkg/core.py", LONG)
    ctx, planner = _prepare_with_provider(
        tmp_path, [SEARCH], "Correct resolve in pkg/api.py."
    )
    assert planner.calls == 1
    assert "def part_777" in _shown(ctx, "pkg/core.py").content


@pytest.mark.parametrize(
    "task",
    [
        "Correct the resolver. Do not change core.py.",
        "Correct the resolver so that it works like core.py.",
        "Correct the resolver.",
    ],
)
def test_a_file_that_is_only_mentioned_decides_nothing(tmp_path, task):
    _write(tmp_path, "core.py", SHORT)
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/core.py", LONG)
    ctx, planner = _prepare_with_provider(tmp_path, [SEARCH, SEARCH], task)
    assert planner.calls >= 1
    assert "def part_777" in _shown(ctx, "pkg/core.py").content


def test_of_two_named_files_the_long_one_is_read(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/api.py", SHORT)
    _write(tmp_path, "pkg/core.py", LONG)
    ctx, planner = _prepare_with_provider(
        tmp_path, [SEARCH], "Correct resolve in pkg/api.py and pkg/core.py."
    )
    assert planner.calls == 1
    assert "def part_777" in _shown(ctx, "pkg/core.py").content
