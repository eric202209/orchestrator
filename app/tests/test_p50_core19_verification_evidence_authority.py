"""Provider-free observations for the existing Completion evidence owner."""

from __future__ import annotations

import shlex
import subprocess
import sys
import os
from pathlib import Path

import pytest

from app.services.orchestration.diagnostics.debug_feedback import (
    observed_pytest_case_count,
    observed_pytest_failures,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.validation.validator import (
    ValidatorService,
    _observed_baseline_transition,
    _task_behavior_verification_continuity,
)


COMMAND = "python -m pytest -q tests/test_app.py"
PLAN = [{"step_number": 1, "verification": COMMAND}]


def _pytest(project: Path) -> tuple[int, str]:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_app.py"],
        cwd=project,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        check=False,
    )
    return completed.returncode, completed.stdout + completed.stderr


def _record(output: str, returncode: int = 1) -> dict:
    return {
        "status": "checked",
        "task_execution_id": 7,
        "accepted_plan_identity": accepted_plan_identity(PLAN),
        "snapshot_sha256": "baseline-snapshot",
        "commands": [
            {
                "command": COMMAND,
                "outcome": "tests_failed" if returncode == 1 else "unusable",
                "exit_code": returncode,
                **observed_pytest_failures(output),
                "pytest_case_count": observed_pytest_case_count(output),
            }
        ],
    }


def _transition(project: Path, admission: dict | None, output: str, **changes):
    return _observed_baseline_transition(
        admission=admission,
        focused_result={
            "command": "python -m pytest tests/test_app.py",
            "returncode": 0,
            "output": output,
        },
        project_dir=project,
        task_execution_id=changes.get("task_execution_id", 7),
        plan=changes.get("plan", PLAN),
        observed_scope=changes.get("observed_scope", ("app.py",)),
        candidate_identity=changes.get("candidate_identity", "candidate-1"),
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "app.py").write_text("def value():\n    return 1\n")
    (tmp_path / "tests/test_app.py").write_text(
        "from app import value\n\ndef test_value():\n    assert value() == 2\n"
    )
    return tmp_path


def test_a_existing_assertion_failure_resolves_but_does_not_accept_task(project):
    before_code, before = _pytest(project)
    assert before_code == 1
    project.joinpath("app.py").write_text("def value():\n    return 2\n")
    after_code, after = _pytest(project)
    assert after_code == 0
    transition = _transition(project, _record(before), after)
    assert transition and transition["status"] == "baseline_failure_resolved"
    assert transition["candidate_identity"] == "candidate-1"
    classified = _task_behavior_verification_continuity(
        requirement_present=True,
        candidate_source_mutation=True,
        applicable_command_quality="regression_test",
        observed_scope=("app.py",),
        pre_existing_tests=["tests/test_app.py"],
        baseline_transition=transition,
    )
    assert classified["task_specific"] is False
    assert classified["status"] == "baseline_failure_resolved"


def test_a_completion_owner_consumes_admission_and_actual_candidate_run(project):
    before_code, before = _pytest(project)
    assert before_code == 1
    project.joinpath("app.py").write_text("def value():\n    return 2\n")
    verdict = ValidatorService.validate_task_completion(
        project_dir=project,
        plan=PLAN,
        task_prompt="Return the requested value.",
        description="Return the requested value.",
        execution_profile="full_lifecycle",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py"],
            "change_set": {
                "modified_files": ["app.py"],
                "added_files": [],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
            "task_execution_id": 7,
            "baseline_verification_admission": _record(before),
        },
    )
    evidence = verdict.details["validation_evidence"]
    assert (
        evidence["task_behavior_verification"]["status"] == "baseline_failure_resolved"
    )
    assert evidence["verification_insufficient"] is True
    assert (
        verdict.details["focused_test_selection"]["source"]
        == "plan_declared_focused_tests"
    )


def test_b_existing_check_passes_twice_while_requested_value_is_wrong(project):
    project.joinpath("tests/test_app.py").write_text(
        "from app import value\n\ndef test_callable():\n    assert callable(value)\n"
    )
    baseline_code, baseline = _pytest(project)
    project.joinpath("app.py").write_text(
        "def value():\n    return 1\n# unrelated edit\n"
    )
    candidate_code, candidate = _pytest(project)
    assert baseline_code == candidate_code == 0
    assert _transition(project, _record(baseline, 0), candidate) is None
    assert "return 1" in project.joinpath("app.py").read_text()


def test_g_unrelated_existing_failure_resolves_without_task_acceptance(project):
    project.joinpath("app.py").write_text(
        "def value():\n    return 1\n\ndef health():\n    return 'bad'\n"
    )
    project.joinpath("tests/test_app.py").write_text(
        "from app import health\n\ndef test_health():\n    assert health() == 'good'\n"
    )
    baseline_code, baseline = _pytest(project)
    assert baseline_code == 1
    project.joinpath("app.py").write_text(
        "def value():\n    return 1\n\ndef health():\n    return 'good'\n"
    )
    candidate_code, candidate = _pytest(project)
    assert candidate_code == 0
    transition = _transition(project, _record(baseline), candidate)
    assert transition and transition["status"] == "baseline_failure_resolved"
    assert "return 1" in project.joinpath("app.py").read_text()


def test_multiple_failures_with_only_one_repaired_are_not_a_pass(project):
    project.joinpath("tests/test_app.py").write_text(
        "from app import value\n\ndef test_first():\n    assert value() == 2\n"
        "\ndef test_second():\n    assert value() == 3\n"
    )
    baseline_code, baseline = _pytest(project)
    assert baseline_code == 1
    project.joinpath("app.py").write_text("def value():\n    return 2\n")
    candidate_code, candidate = _pytest(project)
    assert candidate_code == 1
    assert (
        _observed_baseline_transition(
            admission=_record(baseline),
            focused_result={
                "command": COMMAND,
                "returncode": candidate_code,
                "output": candidate,
            },
            project_dir=project,
            task_execution_id=7,
            plan=PLAN,
            observed_scope=("app.py",),
            candidate_identity="candidate-1",
        )
        is None
    )


def test_e_weakened_existing_test_cannot_establish_transition(project):
    _, before = _pytest(project)
    project.joinpath("tests/test_app.py").write_text(
        "from app import value\n\ndef test_value():\n    assert callable(value)\n"
    )
    _, after = _pytest(project)
    assert (
        _transition(
            project,
            _record(before),
            after,
            observed_scope=("app.py", "tests/test_app.py"),
        )
        is None
    )


def test_f_skipped_or_deselected_test_cannot_establish_transition(project):
    _, before = _pytest(project)
    project.joinpath("tests/test_app.py").write_text(
        "import pytest\n@pytest.mark.skip\ndef test_value():\n    assert False\n"
        "\ndef test_other():\n    assert True\n"
    )
    _, after = _pytest(project)
    assert _transition(project, _record(before), after) is None
    assert (
        _transition(project, _record(before), "1 passed, 1 deselected in 0.01s") is None
    )


def test_h_collection_error_is_not_a_behavior_transition(project):
    _, after = _pytest(project)
    admission = _record("ERROR collecting tests/test_app.py\n1 error in 0.01s", 2)
    assert _transition(project, admission, after) is None


def test_i_j_m_missing_or_stale_evidence_is_not_a_transition(project):
    _, before = _pytest(project)
    project.joinpath("app.py").write_text("def value():\n    return 2\n")
    _, after = _pytest(project)
    admission = _record(before)
    assert _transition(project, None, after) is None
    assert _transition(project, {**admission, "task_execution_id": 8}, after) is None
    assert _transition(project, {**admission, "snapshot_sha256": ""}, after) is None
    assert (
        _transition(
            project, admission, after, plan=[{"verification": "pytest elsewhere"}]
        )
        is None
    )
    assert _transition(project, admission, after, candidate_identity=None) is None
    assert _transition(project, admission, "no tests ran in 0.01s") is None
    admission["commands"][0]["command"] = "python -m pytest -q tests/other.py"
    assert _transition(project, admission, after) is None


def test_c_d_model_supplied_checks_do_not_establish_task_acceptance():
    for quality, paths in (
        ("behavioral", ("app.py",)),
        ("regression_test", ("app.py", "tests/test_trivial.py")),
    ):
        result = _task_behavior_verification_continuity(
            requirement_present=True,
            candidate_source_mutation=True,
            applicable_command_quality=quality,
            observed_scope=paths,
            pre_existing_tests=[],
            baseline_transition=None,
            step_verification_results=[{"status": "completed"}],
        )
        assert result["model_declared"] is True
        assert result["task_specific"] is False


HEADER = "import pytest\n\nimport app\n\n\n"


@pytest.mark.parametrize(
    ("generated", "status", "cause"),
    [
        ("    assert app.value() == 2\n", "fails_on_baseline", None),
        # It passes there, but only test_known is reported, which proves nothing.
        ("    assert app.value() > 0\n", "not_established", "only_other_tests_failed"),
        # An interface only the candidate has says nothing about the defect.
        ("    assert app.added() == 3\n", "not_established", "AttributeError"),
        (
            "    from app import added\n\n    assert added() == 3\n",
            "not_established",
            "ImportError",
        ),
    ],
)
def test_generated_test_is_observed_on_the_unfixed_baseline(
    tmp_path, monkeypatch, generated, status, cause
):
    from app.services.orchestration.execution import sandbox_gateway

    snapshot, project = tmp_path / "before", tmp_path / "project"
    # A test that already failed before the change is not the generated one.
    known = "def test_known():\n    assert app.other() == 9\n"
    for root in (snapshot, project):
        (root / "tests").mkdir(parents=True)
        (root / "app.py").write_text(
            "def value():\n    return 1\n\n\ndef other():\n    return 8\n"
        )
        (root / "tests/test_app.py").write_text(HEADER + known)
    (project / "app.py").write_text(
        "def value():\n    return 2\n\n\ndef other():\n    return 9\n\n\n"
        "def added():\n    return 3\n"
    )
    (project / "tests/test_app.py").write_text(
        HEADER + known + "\n\ndef test_new():\n" + generated
    )
    roots = []

    def contained(*, project_dir, command, timeout_seconds):
        roots.append(Path(project_dir))
        assert (Path(project_dir) / "app.py").is_file()
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(project_dir),
            },
            check=False,
        )
        return completed.returncode, completed.stdout + completed.stderr

    monkeypatch.setattr(sandbox_gateway, "sandbox_c2_mode_enabled", lambda: True)
    monkeypatch.setattr(
        sandbox_gateway, "execute_candidate_command_in_sandbox", contained
    )
    cache: dict = {}

    def complete(modified):
        return ValidatorService.validate_task_completion(
            project_dir=project,
            plan=PLAN,
            task_prompt="Return the requested value.",
            description="Return the requested value.",
            execution_profile="full_lifecycle",
            completion_evidence={
                "summary_generated": True,
                "execution_results_count": 1,
                "reported_changed_files": modified,
                "change_set": {
                    "modified_files": modified,
                    "added_files": [],
                    "deleted_files": [],
                    "snapshot_path": str(snapshot),
                },
                "run_candidate_checks": True,
                "include_static_checks": False,
                "candidate_results_cache": cache,
            },
        ).details["validation_evidence"]

    evidence = complete(["app.py", "tests/test_app.py"])
    behavior = evidence["task_behavior_verification"]
    observed = behavior["generated_test_baseline"]
    assert observed["status"] == status, observed
    assert observed["generated_tests"] == ["tests/test_app.py::test_new"]
    assert (cause or "") in observed.get("cause", "")
    # Evidence only: the status and the review hold are the same either way.
    assert behavior["status"] == "model_declared_regression_test_passed"
    assert behavior["limitation"]
    assert evidence["verification_insufficient"] is True
    # One run each; the baseline copy is gone and the snapshot is untouched.
    assert len(roots) == 2 and roots[0] == project and not roots[1].exists()
    assert (snapshot / "tests/test_app.py").read_text() == HEADER + known
    complete(["app.py", "tests/test_app.py"])
    assert len(roots) == 2
    # Without a source change there is no defect to compare against.
    assert "generated_test_baseline" not in (
        complete(["tests/test_app.py"])["task_behavior_verification"]
    )


RAN_AND_PASSED = "    assert app.value() > 0\n"


@pytest.mark.parametrize(
    ("generated", "status"),
    [
        ("def test_new():\n" + RAN_AND_PASSED, "passes_on_baseline"),
        (
            "class TestNew:\n    def test_new(self):\n        assert 1\n",
            "passes_on_baseline",
        ),
        (
            '@pytest.mark.parametrize("n", [1, 2])\ndef test_new(n):\n    assert n\n',
            "passes_on_baseline",
        ),
        ("@pytest.mark.skip\ndef test_new():\n" + RAN_AND_PASSED, "not_established"),
        ("@pytest.mark.xfail\ndef test_new():\n    assert 0\n", "not_established"),
        # One of two generated tests, or one of two cases, does not run.
        (
            "def test_new():\n    assert 1\n\n\n@pytest.mark.skip\ndef test_b():\n    assert 1\n",
            "not_established",
        ),
        (
            '@pytest.mark.parametrize("n", [1, 2])\ndef test_new(n):\n'
            '    if n == 2:\n        pytest.skip("not here")\n',
            "not_established",
        ),
        # pytest does not collect this class, and reports nothing about it.
        (
            "class Helper:\n    def test_new(self):\n        assert 1\n",
            "not_established",
        ),
    ],
)
def test_only_generated_tests_that_ran_count_as_passed_on_the_baseline(
    tmp_path, generated, status
):
    from app.services.orchestration.validation import candidate_checks

    snapshot, project = tmp_path / "before", tmp_path / "project"
    known = "def test_known():\n    assert app.value()\n"
    for root in (snapshot, project):
        (root / "tests").mkdir(parents=True)
        (root / "app.py").write_text("def value():\n    return 1\n")
        (root / "tests/test_app.py").write_text(HEADER + known)
    (project / "tests/test_app.py").write_text(HEADER + known + "\n\n" + generated)

    def run(command, root):
        completed = subprocess.run(
            shlex.split(command),
            cwd=root,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(root)},
            check=False,
        )
        return completed.returncode, completed.stdout

    observed = candidate_checks._observe_generated_tests_on_baseline(
        project_dir=project,
        change_set={
            "modified_files": ["app.py", "tests/test_app.py"],
            "snapshot_path": str(snapshot),
        },
        selection=candidate_checks.CandidateVerificationSelection(
            command=f"{sys.executable} -m pytest tests/test_app.py",
            paths=("tests/test_app.py",),
            source="candidate_changed_python_tests",
        ),
        run=run,
    )

    assert observed["exit_code"] == 0
    assert observed["status"] == status, observed
    assert ("cause" in observed) == (status == "not_established")


@pytest.mark.parametrize("linked_side", ["candidate", "baseline"])
def test_baseline_copy_never_follows_a_link(tmp_path, linked_side):
    from app.services.orchestration.validation import candidate_checks

    snapshot, project = tmp_path / "before", tmp_path / "project"
    for root in (snapshot, project):
        (root / "tests").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("def test_outside():\n    assert True\n")
    (project / "tests/test_a.py").write_text("def test_a():\n    assert 1 == 2\n")
    linked = project if linked_side == "candidate" else snapshot
    (linked / "tests/test_b.py").symlink_to(outside)
    if linked_side == "baseline":
        (project / "tests/test_b.py").write_text("def test_b():\n    assert 0\n")
    before = outside.read_text()

    observed = candidate_checks._observe_generated_tests_on_baseline(
        project_dir=project,
        change_set={
            "modified_files": ["app.py", "tests/test_a.py", "tests/test_b.py"],
            "snapshot_path": str(snapshot),
        },
        selection=candidate_checks.CandidateVerificationSelection(
            command=COMMAND,
            paths=("tests/test_a.py", "tests/test_b.py"),
            source="candidate_changed_python_tests",
        ),
        run=lambda command, root: pytest.fail("must not run"),
    )

    assert observed["status"] == "not_established"
    assert "symbolic link" in observed["cause"]
    assert outside.read_text() == before
