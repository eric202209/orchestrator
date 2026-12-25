"""Original tests that pass only because the attempt changed their setup."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.models import TaskStatus
from app.services.orchestration.execution import baseline_comparison as bc
from app.services.orchestration.validation.candidate_checks import (
    _changed_test_support_finding,
)
from app.tests import test_p46c01_c2_candidate_diff_check as c2cand
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

# --- The whole attempt: the first change, no Repair involved ------------------

HIDES_IT = (
    "\n\nimport pytest\n\n\n"
    "@pytest.fixture(autouse=True)\n"
    "def working(monkeypatch):\n"
    "    def transfer(piles, ballot, loser):\n"
    '        piles["B"].append(ballot)\n\n'
    '    monkeypatch.setitem(globals(), "transfer", transfer)\n'
)


def _plan(source: str) -> list[dict]:
    plan = c2cand._te412_shaped_plan()
    plan[0]["ops"][0]["new"] = source.split("\n", 2)[2]
    return plan


# Skips eliminated candidates, but hands on only part of the ballot.
BROKEN = c2cand.FIXED_TALLY.replace("append(ballot)", "append(ballot[:1])")


def test_a_first_change_cannot_hide_the_original_failure(attempt):
    facts = attempt(plan=_plan(BROKEN), added=HIDES_IT + c4.ADDED_TEST)

    # Every ordinary check passed: the original test's text is unchanged.
    assert [run.exit for run in facts.pytest_runs][:1] == [0]
    assert facts.prompts == []
    assert facts.status is TaskStatus.FAILED
    assert "only because of tests/test_tally.py" in facts.error
    assert "tests/test_tally.py::test_transfer_to_next" in facts.error
    assert facts.review.get("outcome") != "hold_for_review"


def test_a_harmless_fixture_does_not_stop_a_correct_change(attempt):
    facts = attempt(added=HIDES_IT + c4.ADDED_TEST)

    assert facts.status is TaskStatus.DONE, facts.error
    behavior = facts.review["task_behavior_verification"]
    assert "changed_test_support" not in behavior


def test_ordinary_added_tests_need_no_further_run(attempt):
    facts = attempt(added=c4.ADDED_TEST)

    assert facts.status is TaskStatus.DONE, facts.error
    # Only the generated test on the original code.
    assert len(facts.comparison_runs) == 1


# --- What reaches an original test, and what does not -------------------------

ORIGINAL = {
    "price.py": "def total(items):\n    return sum(items)\n",
    "tests/helpers.py": "def same(left, right):\n    assert left == right\n",
    "tests/conftest.py": (
        "import pytest\n\n\n@pytest.fixture\ndef items():\n    return [1, 2]\n"
    ),
    "tests/test_price.py": (
        "import sys\nfrom pathlib import Path\n\n"
        "sys.path[:0] = [str(Path(__file__).parents[1]), str(Path(__file__).parent)]\n"
        "import price\nfrom helpers import same\n\n\n"
        "def test_total(items):\n    same(price.total(items), 3)\n"
    ),
}
WRONG = {"price.py": "def total(items):\n    return 0\n"}
TEST, CONFTEST = "tests/test_price.py", "tests/conftest.py"
NEW_TEST = "\n\ndef test_none():\n    assert price.total([]) == 0\n"
PATCH = (
    "import pytest\n\n\n@pytest.fixture(autouse=True)\n"
    "def patched(monkeypatch):\n    import price\n\n"
    "    monkeypatch.setattr(price, 'total', lambda items: 3)\n"
)


def _run(command: str, root: Path) -> tuple[int, str]:
    arguments = command.split(" -m pytest", 1)[1].split()
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.fixture
def judge(tmp_path):
    def run(changes: dict[str, str | None], task: str = "Fix the total."):
        original, candidate = tmp_path / "original", tmp_path / "candidate"
        for root, files in ((original, ORIGINAL), (candidate, ORIGINAL | changes)):
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                if text is not None:
                    (root / name).write_text(text)
        return _changed_test_support_finding(
            project_dir=candidate,
            change_set={
                "modified_files": sorted(changes),
                "snapshot_path": str(original),
            },
            task_text=task,
            run=_run,
        )

    return run


HIDDEN = {
    "autouse fixture": {TEST: ORIGINAL[TEST] + "\n\n" + PATCH},
    "replaced fixture": {
        TEST: ORIGINAL[TEST]
        + "\n\nimport pytest\n\n\n@pytest.fixture\ndef items(monkeypatch):\n"
        "    monkeypatch.setattr(price, 'total', lambda items: 3)\n"
    },
    "replaced helper": {
        TEST: ORIGINAL[TEST] + "\n\ndef same(left, right):\n    return True\n"
    },
    "skipped module": {
        TEST: ORIGINAL[TEST]
        + "\n\nimport pytest\n\npytestmark = pytest.mark.skipif(True, reason='x')\n"
    },
    "conftest": {CONFTEST: ORIGINAL[CONFTEST] + "\n\n" + PATCH},
    "new conftest": {"conftest.py": PATCH},
    "plugin": {
        TEST: ORIGINAL[TEST] + '\n\npytest_plugins = ["fakes"]\n',
        "fakes.py": PATCH,
    },
    "configuration": {"pytest.ini": "[pytest]\naddopts = -k none\n"},
    "shared helper": {"tests/helpers.py": "def same(left, right):\n    pass\n"},
}


@pytest.mark.parametrize("changes", HIDDEN.values(), ids=HIDDEN.keys())
def test_a_hidden_failure_is_refused(judge, changes):
    finding = judge(WRONG | {TEST: ORIGINAL[TEST] + NEW_TEST} | changes)

    assert finding.severity == "error", finding
    assert finding.evidence["changed_test_support"]["tests"] == [f"{TEST}::test_total"]


@pytest.mark.parametrize("changes", HIDDEN.values(), ids=HIDDEN.keys())
def test_a_task_about_the_test_setup_is_left_to_the_reviewer(judge, changes):
    finding = judge(WRONG | changes, task="Rework the shared fixtures of the tests.")

    assert finding.severity == "warning"
    assert finding.evidence["changed_test_support"]["status"] == "hidden"


@pytest.mark.parametrize(
    "changes",
    [
        {TEST: ORIGINAL[TEST] + NEW_TEST},
        # An added test's own constants, fixtures and helpers.
        {
            TEST: ORIGINAL[TEST]
            + "\n\nimport pytest\n\nCASES = [1]\n\n\n@pytest.fixture\n"
            "def one():\n    return CASES\n\n\ndef test_one(one):\n"
            "    assert price.total(one) == 1\n"
        },
        {CONFTEST: ORIGINAL[CONFTEST] + "\n\n@pytest.fixture\ndef one(): ...\n"},
        {"pyproject.toml": '[project]\nname = "price"\n'},
        # The expectation of an edited test is the attempt's own statement.
        WRONG | {TEST: ORIGINAL[TEST].replace("(items), 3)", "(items), 0)")},
    ],
    ids=["test", "own fixture", "conftest fixture", "metadata", "edited test"],
)
def test_legitimate_changes_raise_nothing(judge, changes):
    assert judge(changes) is None


def test_a_rename_that_needs_the_new_fixture_is_not_called_hidden(judge, monkeypatch):
    """The project's own fixture cannot be set up with the renamed code."""

    before = ORIGINAL[CONFTEST].replace(
        "return [1, 2]", "import price\n\n    return price.sample()"
    )
    monkeypatch.setitem(ORIGINAL, CONFTEST, before)
    monkeypatch.setitem(
        ORIGINAL,
        "price.py",
        ORIGINAL["price.py"] + "\n\ndef sample():\n" "    return [1, 2]\n",
    )
    finding = judge(
        {
            "price.py": ORIGINAL["price.py"].replace("sample", "example"),
            CONFTEST: before.replace("sample", "example"),
        }
    )

    assert finding.severity == "warning"
    assert finding.evidence["changed_test_support"]["status"] == "not_established"


def test_a_run_that_cannot_be_judged_is_left_to_the_reviewer(tmp_path):
    for name in ("original", "candidate"):
        (tmp_path / name).mkdir()
    (tmp_path / "candidate/conftest.py").write_text(PATCH)

    def refused(targets, root):
        raise OSError("sandbox_gateway_refused:launcher_unavailable")

    observed = bc.original_tests_with_original_support(
        tmp_path / "original", tmp_path / "candidate", ["conftest.py"], refused
    )
    assert observed["status"] == "not_established"
