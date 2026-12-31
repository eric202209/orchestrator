"""P52-CORE-13: what Repair may change, and on whose word."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.signature_guard import (
    existing_functions_first_changed_by,
)
from app.tests import test_p46c01_c2_candidate_diff_check as c2cand
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

NAMES = "def clean(name):\n    return name.strip()\n"
CLEAN = "def clean(name):\n    return name.strip()"
LOWER = "def clean(name):\n    return name.strip().lower()"
OWN_WRONG = (
    c4.ADDED_TEST + "\n\ndef test_clean():\n    from pkg.names import clean\n\n"
    '    assert clean(" B ") == "b"\n'
)


def _plan_with(op: dict) -> list[dict]:
    """The stored Plan with one more step that changes another file."""

    plan = c4._te412_shaped_plan()
    plan.insert(1, {**plan[0], "ops": [op], "expected_files": [op["path"]]})
    for number, step in enumerate(plan, 1):
        step["step_number"] = number
    return plan


def _names_plan() -> list[dict]:
    """Changes ``pkg/names.py``, but no function that is in it."""

    added = "\n\ndef short(name):\n    return name[:1]\n"
    return _plan_with({"op": "append_file", "path": "pkg/names.py", "content": added})


@pytest.fixture
def project(monkeypatch):
    """The project with more files, and with more tests of its own."""

    def seed(files: dict[str, str], tests: str = "") -> None:
        monkeypatch.setattr(c2cand, "BASE_TEST", c4.BASE_TEST + tests)
        submit = c4._submit_git_backed
        monkeypatch.setattr(
            c4, "_submit_git_backed", lambda db, plan: submit(db, plan, files=files)
        )

    return seed


# --- A test the attempt wrote is not independent evidence ---------------------


def test_existing_code_is_not_changed_because_an_own_test_asks_for_it(attempt, project):
    """The change is right; the attempt's own test expects something else."""

    project({"pkg/names.py": NAMES})
    facts = attempt(
        c4._repair(c4._replace(CLEAN, LOWER, "pkg/names.py")),
        plan=_names_plan(),
        added=OWN_WRONG,
    )

    c4.assert_left_to_review(facts)
    assert len(facts.prompts) == 1
    assert all(".lower()" not in run.files["pkg/names.py"] for run in facts.pytest_runs)
    behavior = facts.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == ["tests/test_tally.py::test_clean"]
    report = behavior["own_failure_report"]
    assert "pkg/names.py::clean" in report and "was not applied" in report
    # What the test itself reports stays readable beside it.
    assert "AssertionError" in report


def test_the_own_test_is_still_corrected(attempt, project):
    project({"pkg/names.py": NAMES})
    facts = attempt(c4._repair(c4._replace('== "b"', '== "B"')), added=OWN_WRONG)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.pytest_runs[-1].exit == 0
    assert "own_failing_tests" not in facts.review["task_behavior_verification"]


def test_a_failing_project_test_still_repairs_existing_code(attempt, project):
    """The change broke it; the correction is in a function it did not touch."""

    project(
        {
            "pkg/names.py": "WIDTH = 2\n\n\ndef pad(name):\n    return name.ljust(WIDTH)\n"
        },
        "\n\ndef test_pad():\n    from pkg.names import pad\n\n"
        '    assert pad("a") == "a "\n',
    )
    repair = c4._replace("ljust(WIDTH)", "ljust(2)", "pkg/names.py")
    facts = attempt(
        c4._repair(repair),
        plan=_plan_with(c4._replace("WIDTH = 2", "WIDTH = 3", "pkg/names.py")),
        added=c4.ADDED_TEST,
    )

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert "ljust(2)" in facts.pytest_runs[-1].files["pkg/names.py"]


def _changed(tmp_path, original, current, *ops, task=""):
    snapshot, root = tmp_path / "before", tmp_path / "now"
    for folder, text in ((snapshot, original), (root, current)):
        folder.mkdir()
        (folder / "m.py").write_text(text)
    return existing_functions_first_changed_by(
        list(ops),
        project_dir=root,
        change_set={"snapshot_path": str(snapshot)},
        task_text=task,
    )


BASE = "import os\n\n\nclass A:\n    def f(self):\n        return 1\n\n    def g(self):\n        return 2\n"
MINE = BASE.replace("return 1", "return 3")


@pytest.mark.parametrize(
    ("op", "task", "expected"),
    [
        (c4._replace("return 2", "return 4", "m.py"), "", ["m.py::A.g"]),
        # The attempt changed it already, or the Task names it.
        (c4._replace("return 3", "return 4", "m.py"), "", []),
        (c4._replace("return 2", "return 4", "m.py"), "g() must return 4", []),
        # A missing import, a new function and a comment change no function.
        (c4._replace("import os", "import os\nimport re", "m.py"), "", []),
        (
            {
                "op": "append_file",
                "path": "m.py",
                "content": "\n\ndef h():\n    pass\n",
            },
            "",
            [],
        ),
        (c4._replace("return 2", "return 2  # two", "m.py"), "", []),
    ],
)
def test_which_functions_only_the_repair_changes(tmp_path, op, task, expected):
    assert _changed(tmp_path, BASE, MINE, op, task=task) == expected


def test_without_the_original_project_nothing_is_established(tmp_path):
    (tmp_path / "m.py").write_text(MINE)
    op = c4._replace("return 2", "return 4", "m.py")
    for change_set in (None, {}, {"snapshot_path": str(tmp_path / "gone")}):
        assert not existing_functions_first_changed_by(
            [op], project_dir=tmp_path, change_set=change_set
        )


# --- Files that are not program code ------------------------------------------

READS = (
    "def limit():\n    import json, pathlib\n\n"
    '    text = (pathlib.Path(__file__).parent / "limits.json").read_text()\n'
    '    return json.loads(text)["limit"]\n'
)
LIMITS = {"pkg/reads.py": READS, "pkg/limits.json": '{"limit": 3}\n'}
LIMIT_TEST = (
    c4.ADDED_TEST + "\n\ndef test_limit():\n    from pkg.reads import limit\n\n"
    "    assert limit() == 5\n"
)


def _data_plan(path="pkg/limits.json", old="3", new="4") -> list[dict]:
    return _plan_with(c4._replace(old, new, path))


def test_a_data_file_the_change_got_wrong_is_corrected(attempt, project):
    project(LIMITS)
    facts = attempt(
        c4._repair(c4._replace('"limit": 4', '"limit": 5', "pkg/limits.json")),
        plan=_data_plan(),
        added=LIMIT_TEST,
    )

    assert "- pkg/limits.json" in facts.prompts[0].split("WHAT YOU MAY CHANGE")[1]
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.pytest_runs[-1].files["pkg/limits.json"] == '{"limit": 5}\n'


@pytest.mark.parametrize(
    "path", ["pkg/other.json", "pytest.ini", "pkg/dist/limits.json", "../limits.json"]
)
def test_a_file_the_plan_does_not_change_or_that_steers_the_tests_is_refused(
    attempt, project, path
):
    project({**LIMITS, "pytest.ini": "[pytest]\n"})
    op = {"op": "write_file", "path": path, "content": '{"limit": 5}\n'}
    facts = attempt(c4._repair(op), plan=_data_plan(), added=LIMIT_TEST)

    c4.assert_left_to_review(facts)
    assert facts.rejections


def test_pytest_settings_are_not_corrected_although_the_plan_writes_them(
    attempt, project
):
    project({"pytest.ini": "[pytest]\n"})
    ini = _data_plan("pytest.ini", "[pytest]\n", "[pytest]\naddopts = -q\n")
    drop = c4._replace("addopts = -q", "addopts = -q --deselect x", "pytest.ini")
    facts = attempt(c4._repair(drop), plan=ini)

    assert "pytest.ini" not in facts.prompts[0].split("WHAT YOU MAY CHANGE")[1]
    assert facts.rejections


def test_an_edit_of_documentation_that_no_longer_fits_is_corrected(
    attempt, project, monkeypatch, c2_env
):
    """Planning refuses such an edit; here the file changes after Planning."""

    project({"README.md": "# Tally\n\nMoves votes.\n"})
    plan = _plan_with(c4._replace("Moves votes.", "Moves to the next.", "README.md"))
    plan[0]["verification"] = c4.VERIFY
    run_contained = c4._run_contained

    def changed_meanwhile(request):
        for path in Path(c2_env["RUNTIME_ROOT"]).glob("tasks/**/README.md"):
            if ".agent" not in path.parts and "next" not in path.read_text():
                path.write_text("# Tally\n\nMoves ballots.\n")
        return run_contained(request)

    monkeypatch.setattr(c4, "_run_contained", changed_meanwhile)
    right = c4._replace("Moves ballots.", "Moves to the next.", "README.md")
    facts = attempt(c4._repair(right), plan=plan, added=c4.ADDED_TEST)

    assert "- README.md" in facts.prompts[0].split("WHAT YOU MAY CHANGE")[1]
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.pytest_runs[-1].files["README.md"] == "# Tally\n\nMoves to the next.\n"


# --- The retired completion_repair role ---------------------------------------


def test_a_configuration_with_the_retired_role_still_starts(tmp_path, monkeypatch):
    """No request used it. Its settings are ignored, its records stay readable."""

    from app.config import Settings
    from app.services.agents.runtime_configuration import BackendRole
    from app.services.orchestration.state.execution_states import OrchestrationPhase

    env = tmp_path / "old.env"
    env.write_text(
        "SECRET_KEY=not-a-secret-only-for-this-test-000000\n"
        "COMPLETION_REPAIR_BACKEND=direct_ollama\nCOMPLETION_REPAIR_MODEL=m\n"
        "COMPLETION_REPAIR_TIMEOUT_SECONDS=77\n"
    )
    monkeypatch.setenv("COMPLETION_REPAIR_ADAPTATION_PROFILE", "ollama_default")
    monkeypatch.delenv("COMPLETION_REPAIR_TIMEOUT_SECONDS", raising=False)
    old = Settings(_env_file=env, RUNTIME_PROFILE="standard")

    assert not hasattr(old, "COMPLETION_REPAIR_BACKEND")
    assert old.COMPLETION_REPAIR_TIMEOUT_SECONDS == 77
    assert "completion_repair" not in {role.value for role in BackendRole}
    assert OrchestrationPhase("completion_repair")
