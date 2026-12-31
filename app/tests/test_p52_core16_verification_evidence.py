"""Evidence of real projects: large suites, own file names, plugins, packages."""

from __future__ import annotations

import base64
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    pytest_stopped,
    unavailable_baseline_modules,
)
from app.services.orchestration.execution import baseline_comparison as bc
from app.services.orchestration.execution import sandbox_dependencies as deps
from app.services.orchestration.execution import sandbox_gateway, sandbox_outcome_report
from app.services.orchestration.execution.execution_flow import (
    _unsupported_environment_refusal,
)
from app.services.orchestration.execution.sandbox_gateway import (
    build_workspace_snapshot,
    dependency_rules,
)
from app.services.orchestration.phases.planning_verification import (
    BASELINE_INDETERMINATE,
    classify_baseline_pytest_result,
)
from app.services.orchestration.planning.plan_checks import is_python_test_path
from app.services.orchestration.validation import candidate_checks
from app.services.orchestration.validation.integrity import check_test_preservation
from app.services.sandbox_bridge.contract import MAX_OUTPUT_BYTES
from app.tests import test_p46c01_c2_candidate_diff_check as c2cand
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests import test_p51_life52_sandbox_dependencies as packages
from app.tests.contained_outcomes import run_with_outcomes

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution
project = packages.project
_write, _files, _entries = packages._write, packages._files, packages._entries

# --- A report that fits -------------------------------------------------------

MANY = (
    "\n\nimport pytest\n\n\n"
    '@pytest.mark.parametrize("n", range(900))\n'
    '@pytest.mark.parametrize("kind", ["with-a-long-descriptive-parameter-name"])\n'
    "def test_every_combination_of_the_table(kind, n):\n    assert n >= 0\n"
)


def test_a_large_test_file_has_a_complete_report_within_the_limit(tmp_path):
    (tmp_path / "test_it.py").write_text(MANY + "\n\ndef test_bad():\n    assert 0\n")
    code, output = run_with_outcomes(tmp_path, ["test_it.py"])
    report = bc.parse_report(output)

    assert code == 1 and len(report.passed) == 900
    assert report.failures == {
        "test_it.py::test_bad": frozenset({("FAILED", "AssertionError")})
    }
    assert len(output.encode()) < MAX_OUTPUT_BYTES / 2


def test_an_own_wrong_test_beside_a_large_suite_is_left_to_the_review(
    attempt, monkeypatch
):
    """Tasks 03 and 07 of P52-EVAL-15: the listing was cut, so the rule was not used."""

    bc._CACHE.clear()
    monkeypatch.setattr(c2cand, "BASE_TEST", c4.BASE_TEST + MANY)
    c4.assert_left_to_review(attempt({"output": "not json"}))


def test_a_broken_original_test_beside_a_large_suite_is_not(attempt, monkeypatch):
    bc._CACHE.clear()
    broken = (
        "\n\ndef test_a_new_pile_is_made():\n"
        "    piles = {}\n"
        '    transfer(piles, ["A", "B"], "A")\n'
        '    assert piles == {"B": [["A", "B"]]}\n'
    )
    monkeypatch.setattr(c2cand, "BASE_TEST", c4.BASE_TEST + MANY + broken)
    facts = attempt({"output": "not json"})
    assert facts.status is TaskStatus.FAILED
    assert facts.review.get("outcome") != "hold_for_review"


def test_a_report_that_does_not_fit_is_none(tmp_path, monkeypatch):
    source = Path(sandbox_outcome_report.__file__).read_text()
    (tmp_path / "small_report.py").write_text(source.replace("60_000", "10"))
    (tmp_path / "test_it.py").write_text("def test_a():\n    pass\n")
    monkeypatch.setattr(sandbox_gateway, "_OUTCOME_PLUGIN", "sandbox_outcome_report")
    code, output = _plain_run(tmp_path, ["-p", "small_report", "test_it.py"])
    assert code == 0 and "test-outcomes:too-large" in output
    assert bc.parse_report(output) is None


def _plain_run(root: Path, arguments: list[str]) -> tuple[int, str]:
    import subprocess
    import sys

    done = subprocess.run(
        # As the Sandbox starts it.
        [sys.executable, "-B", "-c"]
        + ["import sys, pytest\nsys.exit(int(pytest.main(sys.argv[1:])))", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, f"{done.stdout}\n{done.stderr}"


def test_a_project_that_stops_at_the_first_failure_is_still_run_completely(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
    (tmp_path / "test_it.py").write_text(
        "def test_a():\n    assert 0\n\n\ndef test_b():\n    pass\n"
    )
    _code, output = run_with_outcomes(tmp_path, ["test_it.py"])
    assert bc.parse_report(output).passed == {"test_it.py::test_b"}


def test_a_run_that_was_stopped_has_no_report(tmp_path):
    (tmp_path / "conftest.py").write_text(
        "def pytest_runtest_logreport(report):\n    pass\n\n\n"
        "def pytest_runtest_teardown(item):\n    item.session.shouldstop = 'enough'\n"
    )
    (tmp_path / "test_it.py").write_text(
        "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
    )
    _code, output = run_with_outcomes(tmp_path, ["test_it.py"])
    assert "1 passed" in output and bc.parse_report(output) is None


def test_failed_subtests_are_a_failure_of_their_test(tmp_path):
    (tmp_path / "test_it.py").write_text(
        "def test_a(subtests):\n    for n in range(3):\n"
        "        with subtests.test(n=n):\n            assert n != 1\n"
    )
    _code, output = run_with_outcomes(tmp_path, ["test_it.py"])
    report = bc.parse_report(output)
    assert set(report.failures) == {"test_it.py::test_a"} and not report.passed


def test_cut_output_says_so():
    result = SimpleNamespace(
        stdout="." * 50, stderr="", execution_status="EXECUTION_FAILED", truncated=True
    )
    assert "output cut at the Sandbox limit" in sandbox_gateway.contained_output(result)


def test_retained_output_keeps_the_result_at_its_end(monkeypatch, tmp_path):
    text = "." * 20_000 + "\n1 failed, 19999 passed in 3s"
    monkeypatch.setattr(candidate_checks, "_execute_command", lambda **_k: (1, text))
    _code, kept = candidate_checks._run_command(
        project_dir=tmp_path, command="pytest", timeout_seconds=1
    )
    assert kept.endswith("19999 passed in 3s") and "[middle left out]" in kept
    assert len(kept) < 12_100


# --- Test files with a name of the project's own ------------------------------

OWN_NAME = "tests/tests_tally.py"
TESTS = "def test_a():\n    assert True\n"


@pytest.mark.parametrize(
    "path, text, config, expected",
    [
        ("tests/checks_tally.py", TESTS, "", True),
        (
            "pkg/test/tally.py",
            "import unittest\n\n\nclass Tally(unittest.TestCase):\n"
            "    def test_a(self):\n        pass\n",
            "",
            True,
        ),
        # Resembling a test is not enough: it must hold one.
        ("tests/tests_helpers.py", "def make():\n    return 1\n", "", False),
        ("tests/broken.py", "def test_a(:\n", "", False),
        (
            "tests/support.py",
            "import pytest\n\n\n@pytest.fixture\ndef test_client():\n    return 1\n",
            "",
            False,
        ),
        ("tests/conftest.py", TESTS, "", False),
        # Outside a test folder only the project's own setting counts.
        ("pkg/check_tally.py", TESTS, "", False),
        ("pkg/check_tally.py", TESTS, "[pytest]\npython_files = check_*.py\n", True),
        ("pkg/tally.py", "x = 1\n", "[pytest]\npython_files = *.py\n", False),
    ],
)
def test_a_project_file_is_a_test_by_what_it_holds(
    tmp_path, path, text, config, expected
):
    _write(tmp_path, path, text)
    if config:
        _write(tmp_path, "pytest.ini", config)
    assert is_python_test_path(path, tmp_path) is expected
    assert is_python_test_path(path) is False


def _select(root: Path, changed: list[str], plan=()):
    return candidate_checks.select_candidate_verification(
        project_dir=root,
        change_set={"modified_files": changed},
        plan=plan,
        task_prompt="",
    )


def test_only_the_changed_test_files_are_selected(tmp_path):
    _write(tmp_path, OWN_NAME, TESTS)
    _write(tmp_path, "tests/tests_other.py", TESTS)
    _write(tmp_path, "tests/tests_helpers.py", "x = 1\n")
    _write(tmp_path, "pkg.py", "x = 1\n")
    changed = ["pkg.py", OWN_NAME, "tests/tests_helpers.py"]
    assert _select(tmp_path, changed).paths == (OWN_NAME,)
    step = {"verification": "python -m pytest -q tests/tests_other.py"}
    assert _select(tmp_path, ["pkg.py"], [step]).paths == ("tests/tests_other.py",)
    assert _select(tmp_path, ["pkg.py"]).command == ""


def test_a_test_with_an_unusual_name_cannot_be_weakened_unseen(tmp_path):
    before, after = tmp_path / "before", tmp_path / "after"
    _write(before, OWN_NAME, "def test_a():\n    assert 1 + 1 == 2\n")
    _write(after, OWN_NAME, "def make():\n    pass\n")
    change = {"snapshot_path": str(before), "target_path": str(after)}
    changed = check_test_preservation({**change, "modified_files": [OWN_NAME]}, after)
    deleted = check_test_preservation({**change, "deleted_files": [OWN_NAME]}, after)
    for findings in (changed, deleted):
        assert [item.code for item in findings] == ["test_weakened_or_removed"]


def test_the_failure_of_an_unusually_named_test_reaches_the_reviewer(
    attempt, monkeypatch
):
    """Task 06 of P52-EVAL-15: held as a change that no test covers."""

    bc._CACHE.clear()
    plan = c2cand._te412_shaped_plan()
    kept = []
    for step in plan:
        step["verification"] = None
        for op in step.get("ops") or []:
            if op["path"] == c4.TEST:
                op.update(op="write_file", path=OWN_NAME)
                op["content"] = c4.BASE_TEST + c4.WRONG_ADDED
                op.pop("old", None), op.pop("new", None)
                step["expected_files"] = [OWN_NAME]
        if step.get("ops"):
            kept.append(step)
    facts = attempt(plan=kept)
    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["changed_test_paths"] == [OWN_NAME]
    assert "test_skips_eliminated" in str(behavior)


# --- pytest that ended by itself ----------------------------------------------

CRASH = (
    "Traceback (most recent call last):\n"
    '  File "<string>", line 16, in <module>\n'
    '  File "/usr/lib/python3.12/site-packages/_pytest/config/__init__.py", line 9, in main\n'
    '  File "/usr/lib/python3.12/site-packages/_pytest/terminal.py", line 9, in {}\n'
    '  File "{}", line 404, in helper\n'
    "    import missing\n"
    "ModuleNotFoundError: No module named 'props._native'\n"
)
PLUGIN = ".sandbox-deps/props/__init__.py"
FAILED = (
    "=== FAILURES ===\n____ test_a ____\ntests/test_a.py:2: in test_a\n    assert 0\n"
    "E   assert 0\n"
)


@pytest.mark.parametrize(
    "function, phase",
    [
        ("pytest_terminal_summary", "after the tests"),
        ("pytest_load_initial_conftests", "at its start"),
        ("pytest_runtest_protocol", "while running"),
    ],
)
def test_the_end_of_pytest_itself_is_told_from_a_failed_test(function, phase):
    stopped = pytest_stopped("....\n" + CRASH.format(function, PLUGIN))
    assert (stopped.phase, stopped.package) == (phase, "props")
    assert "props._native" in stopped.error


@pytest.mark.parametrize(
    "output",
    [
        "",
        FAILED + "1 failed in 0.1s\n",
        # What a test's own process printed.
        FAILED + "Traceback (most recent call last):\n"
        '  File "<string>", line 1, in <module>\nValueError: x\n1 failed in 0.1s\n',
    ],
)
def test_a_failed_test_is_no_end_of_pytest(output):
    assert pytest_stopped(output) is None


@pytest.mark.parametrize(
    "output, by_environment",
    [
        (CRASH.format("pytest_terminal_summary", PLUGIN), True),
        # The project's own hook raised, or a test failed as well.
        (CRASH.format("pytest_terminal_summary", "tests/conftest.py"), False),
        (FAILED + CRASH.format("pytest_terminal_summary", PLUGIN), False),
    ],
)
def test_only_a_plugin_that_ends_pytest_is_no_fault_of_the_change(
    tmp_path, output, by_environment
):
    ended = candidate_checks._ended_by_environment(1, output, tmp_path)
    assert bool(ended) is by_environment
    assert candidate_checks._ended_by_environment(0, output, tmp_path) is None
    cut = f"..{candidate_checks._MIDDLE_LEFT_OUT}{output}"
    assert candidate_checks._ended_by_environment(1, cut, tmp_path) is None
    missing = unavailable_baseline_modules(output, tmp_path)
    assert missing == (["props"] if by_environment else [])
    refusal = _unsupported_environment_refusal(
        step={"verification": "python -m pytest"},
        step_result={
            "_verification_evidence": [
                {"execution_kind": "host_sandbox", "process_exit_code": 1}
            ]
        },
        output=output,
        baseline={"snapshot_path": str(tmp_path)},
    )
    assert bool(refusal) is by_environment
    assert (
        classify_baseline_pytest_result(
            return_code=1, output=output, pytest_args=("tests",), planned=set()
        )[0]
        == BASELINE_INDETERMINATE
    )


COLLECTION = (
    "=== ERRORS ===\n___ ERROR collecting tests/test_a.py ___\n"
    "tests/test_a.py:1: in <module>\n    import props\n"
    "E   ModuleNotFoundError: No module named 'props'\n"
)


def test_a_module_missing_in_the_sandbox_is_no_fault_of_the_change(tmp_path):
    judge = candidate_checks._ended_by_environment
    _write(tmp_path, "tests/test_a.py", "import props\n")
    assert judge(2, COLLECTION, tmp_path)[0] == "module_unavailable"
    # Any other failure beside it, or an import only the change has, is one.
    assert judge(2, f"{COLLECTION}E   NameError: name 'x'\n", tmp_path) is None
    assert judge(1, COLLECTION, tmp_path) is None
    _write(tmp_path, "tests/test_a.py", "x = 1\n")
    assert judge(2, COLLECTION, tmp_path) is None


# --- Packages -----------------------------------------------------------------

CRASHING = (
    "\n\ndef pytest_addoption(parser):\n    parser.addini('props_mode', 'x')\n\n\n"
    "def pytest_configure(config):\n"
    "    config.addinivalue_line('markers', 'slow_props: x')\n\n\n"
    "@pytest.fixture\ndef prop_source():\n    return 1\n\n\n"
    "def pytest_terminal_summary():\n    import props\n"
)


@pytest.fixture
def unloadable(project):
    """A plugin the project asks for, whose compiled part is too large to send."""

    root, site, worktree = project
    packages._install_plugin(site, "props", "props_plugin", CRASHING)
    _write(site, "props-1.0.dist-info/RECORD", "props/a.py,,\nprops_plugin.py,,\n")
    _write(site, "props/__init__.py", "import props._native\n")
    _write(site, "props/_native.abi3.so", "x" * (dependency_rules().max_file_bytes + 1))
    _write(worktree, "requirements.txt", "props\n")
    _write(worktree, "tests/test_props.py", "import props\n\n\n" + TESTS)
    return root, worktree


def _registers(root: Path, worktree: Path, targets: list[str]) -> bool:
    snapshot, _ = build_workspace_snapshot(worktree)
    entries, _options, _unread = deps.project_environment(
        snapshot, root, dependency_rules(), image_modules={"pytest"}, targets=targets
    )
    return "props-1.0.dist-info/entry_points.txt" in _files(entries) and (
        b"pytest11" in _files(entries)["props-1.0.dist-info/entry_points.txt"]
    )


def test_an_unloadable_plugin_is_left_out_when_no_selected_test_needs_it(unloadable):
    assert not _registers(*unloadable, ["-q", "tests/test_shop.py::test_total"])


@pytest.mark.parametrize("targets", [[], ["tests"], ["tests/test_props.py"], ["gone"]])
def test_it_stays_when_a_selected_test_uses_it(unloadable, targets):
    assert _registers(*unloadable, targets)


@pytest.mark.parametrize(
    "files",
    [
        {"tests/test_shop.py": "def test_a(prop_source):\n    pass\n"},
        {"tests/test_shop.py": "import pytest\n\n\n@pytest.mark.slow_props\n" + TESTS},
        {"tests/conftest.py": "import props\n"},
        {"tests/test_shop.py": "import shop\n" + TESTS, "shop.py": "import props\n"},
        {
            "tests/test_shop.py": "from .helpers import x\n" + TESTS,
            "tests/helpers.py": "import props\nx = 1\n",
        },
        {
            "conftest.py": "pytest_plugins = ['tools.fakes']\n",
            "tools/fakes.py": "import props\n",
        },
        {"pytest.ini": "[pytest]\nprops_mode = strict\n"},
    ],
)
def test_anything_that_speaks_for_the_plugin_keeps_it(unloadable, files):
    root, worktree = unloadable
    for name, text in files.items():
        _write(worktree, name, text)
    assert _registers(root, worktree, ["tests/test_shop.py"])


def test_a_plugin_that_acts_on_every_test_is_kept(unloadable):
    root, worktree = unloadable
    site = deps.project_site_packages(root)
    _write(
        site,
        "props_plugin.py",
        "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef clean():\n    yield\n",
    )
    assert _registers(root, worktree, ["tests/test_shop.py"])


def _limited(monkeypatch, room: int):
    rules = dependency_rules()
    limited = deps.SnapshotRules(
        rules.max_files, room, rules.max_file_bytes, rules.admits
    )
    return limited


def test_packages_of_the_selected_tests_come_first(project, monkeypatch):
    root, site, worktree = project
    noise = random.Random(1).randbytes(60_000).hex()
    _write(site, "alpha/__init__.py", f"X = {noise!r}\n")
    _write(worktree, "scripts/report.py", "import alpha\n")
    snapshot, _ = build_workspace_snapshot(worktree)

    def sent(room, targets):
        entries = deps.project_environment(
            snapshot, root, _limited(monkeypatch, room), targets=targets
        )[0]
        return {name.partition("/")[0] for name in _files(entries)}

    assert {"alpha", "money", "rounding.py"} <= sent(4_000_000, ["tests"])
    tight = sent(20_000, ["tests/test_shop.py"])
    assert {"money", "rounding.py"} <= tight and "alpha" not in tight


def test_unread_documentation_makes_room_for_packages(project, monkeypatch):
    root, _site, worktree = project
    _write(worktree, "docs/guide.txt", "x" * 40_000)
    _write(worktree, "tests/data.txt", "y" * 100)
    targets = ["tests"]

    def environment(room):
        snapshot, _ = build_workspace_snapshot(worktree)
        entries, _options, unread = deps.project_environment(
            snapshot, root, _limited(monkeypatch, room), targets=targets
        )
        return "money/__init__.py" in _files(entries), unread

    assert environment(4_000_000) == (True, set())  # everything fits
    assert environment(45_000) == (True, {"docs/guide.txt"})
    # A test that reads it needs it, also when a package is missing for that.
    _write(worktree, "tests/test_docs.py", "GUIDE = '../docs/guide.txt'\n")
    assert environment(45_000) == (False, set())


def test_a_package_folder_named_test_is_sent_when_it_is_imported(project):
    root, site, worktree = project
    _write(site, "money/test/__init__.py", "RATE = 2\n")
    _write(site, "money/test/tests/test_x.py", "raise RuntimeError\n")
    assert "money/test/__init__.py" not in _files(_entries(root, worktree))
    _write(worktree, "tests/test_rate.py", "from money.test import RATE\n")
    names = _files(_entries(root, worktree))
    assert "money/test/__init__.py" in names
    assert not any("tests/" in name for name in names)


def test_secrets_stay_out_whatever_makes_room(project, monkeypatch):
    root, _site, worktree = project
    _write(worktree, ".env.local", "TOKEN=1\n")
    _write(worktree, "docs/server.key", "secret\n")
    snapshot, _ = build_workspace_snapshot(worktree)
    entries, _options, _unread = deps.project_environment(
        snapshot, root, dependency_rules(), targets=["tests"]
    )
    sent = b"".join(base64.b64decode(e["content"]) for e in [*snapshot, *entries])
    assert b"TOKEN=1" not in sent and b"secret" not in sent
