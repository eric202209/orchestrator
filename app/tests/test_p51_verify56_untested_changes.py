"""P51-VERIFY-56: changed statements that no test of the candidate runs."""

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.services.orchestration.execution import sandbox_gateway, untested_changes

OLD = "def size(value):\n    return len(value)\n"
NEW = '''from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import collections


def size(value, limit=None):
    """How long it is."""
    if limit is not None and len(value) > limit:
        error = "too long"
        raise ValueError(
            error,
        )
    try:
        return len(value)
    except TypeError:
        return 0
'''
TEST = "from app import size\n\n\ndef test_size():\n    assert size('ab') == 2\n"


@dataclass(frozen=True)
class Context:
    verification_stage: str = "completion"


@pytest.fixture
def observe(tmp_path, monkeypatch):
    original, project = tmp_path / "before", tmp_path / "project"
    for root, source in ((original, OLD), (project, NEW)):
        root.mkdir()
        (root / "app.py").write_text(source)
    runs = []

    def contained(context, tool, args, root, seconds):
        runs.append((context.verification_stage, root))
        done = subprocess.run(
            [sys.executable, "-m", tool, "-p", "no:cacheprovider", *args],
            cwd=root,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(root), "PYTEST_ADDOPTS": ""},
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    monkeypatch.setattr(sandbox_gateway, "run_contained_tool", contained)

    def run(test=TEST):
        (project / "test_app.py").write_text(test)
        before = {p: p.read_bytes() for p in project.iterdir()}
        found = untested_changes.untested_changes(
            Context(),
            project_dir=project,
            original=original,
            sources=["app.py"],
            tests=["test_app.py"],
            pytest_args=["-q", "test_app.py"],
            seconds=30,
        )
        # The candidate itself is neither run nor changed.
        assert {p: p.read_bytes() for p in project.iterdir()} == before
        assert all(root != project and not root.exists() for _, root in runs)
        assert all(stage == "untested_changes" for stage, _ in runs)
        return found

    run.project, run.runs = project, runs
    return run


def test_places_no_test_runs_are_named(observe):
    found = observe()
    assert found["places"] == [
        {"path": "app.py", "line": 10, "last_line": 13, "text": 'error = "too long"'},
        {"path": "app.py", "line": 17, "last_line": 17, "text": "return 0"},
    ]
    assert (found["untested_statements"], found["place_count"]) == (3, 2)
    assert found["changed_statements"] > 3


def test_nothing_is_named_when_every_changed_statement_ran(observe):
    found = observe(
        TEST + "    assert size(3) == 0\n"
        "    try:\n        size('abc', 1)\n    except ValueError:\n        pass\n"
    )
    assert found["places"] == [] and found["untested_statements"] == 0


@pytest.mark.parametrize(
    "test",
    [
        TEST.replace("== 2", "== 3"),
        TEST + "\n\ndef test_trace():\n    import sys\n    sys.settrace(None)\n",
        # What a started process runs is not seen.
        "import subprocess\n" + TEST,
    ],
    ids=["failing", "tracing_taken_over", "other_process"],
)
def test_nothing_is_claimed_when_it_is_not_established(observe, test):
    assert observe(test) is None


def test_only_naming_a_process_function_starts_none(observe):
    assert observe("import os\n\nREFUSED = [os.system]  # subprocess\n" + TEST)


def test_a_project_file_of_that_name_is_not_replaced(observe):
    (observe.project / "sandbox_line_recorder.py").write_text("")
    assert observe() is None and not observe.runs


def test_only_changed_statements_count():
    after = OLD + "\n\ndef other():\n    return 1\n"
    assert untested_changes.changed_statements(OLD, after) == [(6, 6)]
    assert untested_changes.changed_statements(OLD, OLD) == []


def test_the_recorder_is_shipped_beside_its_owner():
    owner = Path(untested_changes.__file__)
    assert owner.with_name(f"{untested_changes._RECORDER}.py").is_file()
