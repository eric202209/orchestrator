"""A project's installed packages reach the contained pytest run."""

from __future__ import annotations

import base64
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.models import Project, Task
from app.services.orchestration.diagnostics.debug_feedback import (
    unavailable_baseline_modules,
)
from app.services.orchestration.execution import sandbox_dependencies as deps
from app.services.orchestration.execution.sandbox_gateway import (
    DEPENDENCY_RULES,
    _with_project_dependencies,
    build_workspace_snapshot,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.sandbox_bridge.contract import (
    MAX_SNAPSHOT_FILES,
    decode_workspace_snapshot,
)
from app.tests import test_pr20_reset03c_validator_runner_failures as runners

c2_route = runners.c2_route


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """The project folder, its site-packages, and the attempt's worktree."""
    root = tmp_path / "project"
    site = root / ".venv" / "lib" / "python3.12" / "site-packages"
    _write(site, "money/__init__.py", "from rounding import half_up\n")
    _write(site, "money/tests/test_money.py", "raise RuntimeError\n")
    _write(site, "money/_fast.so", "binary")
    _write(site, "money/server.key", "secret")
    _write(site, "money-1.0.dist-info/RECORD", "money/__init__.py,,\n")
    _write(site, "money-1.0.dist-info/METADATA", "Name: money\nVersion: 1.0\n")
    _write(site, "rounding.py", "def half_up(value):\n    return int(value + 0.5)\n")
    _write(site, "unused/__init__.py", "")
    worktree = tmp_path / "worktree"
    _write(worktree, "shop.py", "from money import half_up\n")
    _write(
        worktree,
        "tests/test_shop.py",
        "from importlib.metadata import version\nfrom shop import half_up\n\n\n"
        "def test_total():\n    assert half_up(1.5) == 2\n"
        "    assert version('money') == '1.0'\n",
    )
    return root, site, worktree


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _entries(root: Path, worktree: Path) -> list[dict]:
    snapshot, _ = build_workspace_snapshot(worktree)
    return deps.dependency_entries(
        snapshot, root, DEPENDENCY_RULES, image_modules={"pytest"}
    )


def _names(entries: list[dict]) -> set[str]:
    return {str(entry["path"]).removeprefix(".sandbox-deps/") for entry in entries}


def test_imported_packages_and_their_imports_are_sent(project):
    root, _, worktree = project
    entries = _entries(root, worktree)
    assert _names(entries) == {
        "money/__init__.py",
        "money/_fast.so",
        "money-1.0.dist-info/METADATA",
        "rounding.py",
    }
    snapshot, _ = build_workspace_snapshot(worktree)
    decode_workspace_snapshot(sorted([*snapshot, *entries], key=lambda e: e["path"]))


def test_pytest_imports_the_sent_packages(project, tmp_path):
    root, _, worktree = project
    snapshot, _ = build_workspace_snapshot(worktree)
    staged = tmp_path / "staged"
    for entry in [*snapshot, *_entries(root, worktree)]:
        _write(staged, entry["path"], base64.b64decode(entry["content"]).decode())
    option = deps.dependency_pytest_arguments(snapshot, src_layout=False)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    run = subprocess.run(
        [*command, *option, "tests"], cwd=staged, capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout


def test_without_a_matching_virtualenv_nothing_changes(project, tmp_path):
    _, _, worktree = project
    assert _entries(tmp_path, worktree) == []


def test_symlinked_files_are_not_followed(project, tmp_path):
    root, site, worktree = project
    _write(tmp_path, "secret.py", "TOKEN = 1\n")
    (site / "money" / "secret.py").symlink_to(tmp_path / "secret.py")
    assert "money/secret.py" not in _names(_entries(root, worktree))


def test_a_package_over_the_bound_is_left_out(project):
    root, site, worktree = project
    for number in range(MAX_SNAPSHOT_FILES):
        _write(site, f"money/part_{number}.py", "")
    assert _entries(root, worktree) == []


def test_project_modules_are_never_replaced(project):
    root, _, worktree = project
    _write(worktree, "money.py", "half_up = round\n")
    assert _entries(root, worktree) == []


@pytest.mark.parametrize(
    "name, text, expected",
    [
        ("pytest.ini", "[pytest]\npythonpath = lib\n", "lib .sandbox-deps"),
        (
            "pyproject.toml",
            '[tool.pytest.ini_options]\npythonpath = ["lib", "app"]\n',
            "lib app .sandbox-deps",
        ),
        (
            "pyproject.toml",
            '[tool.pytest]\npythonpath = ["lib"]\n',
            "lib .sandbox-deps",
        ),
        ("pytest.toml", '[pytest]\npythonpath = ["lib"]\n', "lib .sandbox-deps"),
        ("setup.cfg", "[metadata]\nname = x\n", ".sandbox-deps"),
        ("pyproject.toml", "not toml", None),
    ],
)
def test_the_projects_own_test_path_is_kept(project, name, text, expected):
    _, _, worktree = project
    _write(worktree, name, text)
    snapshot, _ = build_workspace_snapshot(worktree)
    arguments = deps.dependency_pytest_arguments(snapshot, src_layout=False)
    assert arguments == (
        None if expected is None else [f"--override-ini=pythonpath={expected}"]
    )


def test_a_dependency_missing_its_own_module_is_an_environment_limit(tmp_path):
    output = (
        ".sandbox-deps/money/__init__.py:1: in <module>\n"
        "    import _money_native\n"
        "E   ModuleNotFoundError: No module named '_money_native'\n"
    )
    assert unavailable_baseline_modules(output, tmp_path) == ["_money_native"]


def test_compiled_extensions_are_sent_when_they_fit(project):
    root, site, worktree = project
    _write(site, "money/__init__.py", "from rounding import half_up\nimport _native\n")
    _write(site, "_native.cpython-312-aarch64-linux-gnu.so", "binary")
    _write(site, "money/_huge.so", "x" * (DEPENDENCY_RULES.max_file_bytes + 1))
    names = _names(_entries(root, worktree))
    assert {"money/_fast.so", "_native.cpython-312-aarch64-linux-gnu.so"} <= names
    assert "money/_huge.so" not in names and "money/__init__.py" in names


@pytest.mark.parametrize(
    "frame, expected",
    [(".sandbox-deps/money/core.py", ["money"]), ("tests/conftest.py", [])],
)
def test_only_a_package_that_cannot_load_is_an_environment_limit(
    tmp_path, frame, expected
):
    """The same error in project code stays a finding about the code."""

    output = (
        "ImportError while loading conftest '/ws/src/tests/conftest.py'.\n"
        f"{frame}:26: in <module>\n"
        "    from . import _native\n"
        "E   ImportError: cannot import name '_native' from partially initialized\n"
    )
    assert unavailable_baseline_modules(output, tmp_path) == expected


def test_the_gateway_uses_the_attempts_own_project(project, db_session):
    root, _, worktree = project
    owner = Project(name="shop", workspace_path=str(root))
    db_session.add(owner)
    db_session.flush()
    task = Task(project_id=owner.id, title="Total")
    db_session.add(task)
    db_session.commit()
    snapshot, digest = build_workspace_snapshot(worktree)
    context = SimpleNamespace(db=db_session, task_id=task.id)
    sent, sent_digest, option = _with_project_dependencies(
        context, snapshot, digest, src_layout=True
    )
    assert "rounding.py" in _names(sent) and sent_digest != digest
    assert decode_workspace_snapshot(sent)[1] == sent_digest
    # No test starts a process, so no command plugin is sent or asked for.
    assert option == ["--override-ini=pythonpath=src .sandbox-deps"]


@pytest.mark.parametrize(
    "addopts, kept",
    [
        ("--verbose --cov-append --cov-report term --cov tinydb", "--verbose"),
        ("-n auto -ra --cov=pkg --strict-markers", "-ra --strict-markers"),
        ("-n4 --ds=site.settings", "--ds=site.settings"),
        ("-ra", None),
        ("", None),
    ],
)
def test_only_reporting_plugin_options_are_dropped(project, addopts, kept):
    _, _, worktree = project
    _write(worktree, "pytest.ini", f"[pytest]\naddopts = {addopts}\n")
    snapshot, _ = build_workspace_snapshot(worktree)
    expected = [] if kept is None else [f"--override-ini=addopts={kept}"]
    assert deps.runner_option_override(snapshot) == expected


def test_an_option_of_an_unavailable_plugin_is_an_environment_limit(tmp_path):
    output = "ERROR: usage: -c\n-c: error: unrecognized arguments: --ds=x\n"
    assert unavailable_baseline_modules(output, tmp_path) == []
    _write(tmp_path, "pytest.ini", "[pytest]\naddopts = --ds=x\n")
    assert unavailable_baseline_modules(output, tmp_path) == ["--ds"]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pytest.ini": "[pytest]\naddopts = --cov=x --cov-fail-under=90\n"}, "90"),
        ({"pytest.ini": "[pytest]\naddopts = --cov x --cov-fail-under 85\n"}, "85"),
        (
            {
                "pyproject.toml": "[tool.pytest.ini_options]\naddopts = '--cov'\n"
                "[tool.coverage.report]\nfail_under = 80\n"
            },
            "80",
        ),
        (
            {
                "pytest.ini": "[pytest]\naddopts = --cov\n",
                ".coveragerc": "[report]\nfail_under = 75\n",
            },
            "75",
        ),
        ({"pytest.ini": "[pytest]\naddopts = --cov --html=r.html -n 4\n"}, None),
        ({"pytest.ini": "[pytest]\naddopts = --cov --cov-fail-under=0\n"}, None),
        # A threshold the ordinary test run does not apply is not its requirement.
        ({".coveragerc": "[report]\nfail_under = 75\n"}, None),
        ({}, None),
    ],
)
def test_a_coverage_requirement_is_recognised(tmp_path, files, expected):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    assert deps.unenforced_coverage_threshold(tmp_path) == expected


def test_an_unmeasured_coverage_requirement_keeps_the_change_in_review(
    tmp_path, c2_route
):
    """The original configuration counts, also when the candidate drops it."""

    c2_route(0)
    root = runners._project(tmp_path, "ok")
    (root / "pytest.ini").write_text("[pytest]\naddopts = --cov --cov-fail-under=90\n")
    snapshot = tmp_path / "pre-run"
    shutil.copytree(root, snapshot, symlinks=True)
    (root / "mod.py").write_text("X = 1\nY = 2\n")
    (root / "pytest.ini").write_text("[pytest]\n")
    files = ["mod.py", "pytest.ini"]

    verdict = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=[
            {"step_number": 1, "description": "Add Y", "expected_files": files},
            {
                "step_number": 2,
                "description": "Test",
                "verification": "python -m pytest -q tests/test_ok.py",
            },
        ],
        task_prompt="Add a constant Y = 2 to mod.py.",
        execution_profile="full_lifecycle",
        validation_severity="standard",
        completion_evidence={
            "candidate_delta_required": True,
            "run_candidate_checks": True,
            "summary_generated": True,
            "execution_results_count": 2,
            "reported_changed_files": files,
            "step_verification_results": [{"step_number": 2, "status": "passed"}],
            "change_set": {
                "added_files": [],
                "modified_files": files,
                "deleted_files": [],
                "snapshot_path": str(snapshot),
            },
        },
    )
    assert verdict.status == "warning", verdict.reasons
    evidence = verdict.details["validation_evidence"]
    assert evidence["verification_insufficient"] is True
    assert evidence["task_behavior_verification"]["checks_not_executed"] == [
        "coverage_threshold"
    ]
    assert any("90% test coverage" in reason for reason in verdict.reasons)
