"""PR20-RESET-03C: Validator runner process-start failures are typed findings.

A focused pytest, static check or ``git diff --check`` whose process cannot be
started becomes a non-repairable infrastructure finding instead of an
``OSError`` escaping ``validate_candidate_delta``.  A temporary-directory
cleanup failure after a completed run keeps the real return code.  All tests
are offline: temporary workspaces, real local subprocesses.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.validation import candidate_checks
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_pr20_reset03a_acceptance_runner_failures import (
    ACCEPTANCE_PROMPT,
    START_FAILURES,
    _project_python,
    _run_acceptance,
)


def _project(tmp_path: Path, python_kind: str, *, style_gates: bool = False) -> Path:
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (root / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (root / "README.md").write_text("readme\n", encoding="utf-8")
    if style_gates:
        (root / "pyproject.toml").write_text("[tool.black]\n", encoding="utf-8")
        (root / ".flake8").write_text("[flake8]\n", encoding="utf-8")
    _project_python(root, python_kind)
    return root


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)


def _validate(root: Path, files: list[str], **kwargs):
    return candidate_checks.validate_candidate_delta(
        project_dir=root,
        change_set={"modified_files": files},
        plan=[{"step_number": 1, "description": "x", "expected_files": files}],
        task_prompt=kwargs.pop("task_prompt", "Fix it."),
        timeout_seconds=60,
        **kwargs,
    )


def _assert_start_failure(finding, *, rule_id: str, source: str, errno_name: str):
    assert finding.rule_id == rule_id
    assert finding.source == source
    assert finding.category == "infrastructure"
    assert (finding.severity, finding.attribution) == ("error", "unknown")
    assert finding.repairable is False
    assert finding.evidence["returncode"] is None
    assert finding.evidence["output"] == ""
    assert finding.evidence["infrastructure_failure"] == "process_start_failure"
    assert finding.evidence["error"]["errno"] == errno_name
    assert set(finding.evidence["error"]) == {"type", "errno"}


@pytest.mark.parametrize("kind, errno_name", START_FAILURES)
def test_focused_pytest_start_failure_is_infrastructure_finding(
    tmp_path, kind, errno_name
):
    root = _project(tmp_path, kind)

    run = _validate(root, ["tests/test_ok.py"], include_static_checks=False)

    assert run.selection.command
    assert run.commands_run == (run.selection.command,)
    [finding] = run.findings
    _assert_start_failure(
        finding,
        rule_id="focused_pytest_infrastructure_failure",
        source="pytest",
        errno_name=errno_name,
    )
    assert finding.evidence["command"] == run.selection.command
    # Never str(exc): no shebang target or cwd path in the error evidence.
    assert str(tmp_path) not in json.dumps(finding.evidence["error"])


def test_unstarted_focused_run_is_not_reused_as_acceptance_evidence(tmp_path):
    root = _project(tmp_path, "missing_interpreter")
    prompt = (
        "Fix.\n\nAcceptance criteria:\n"
        "- `python -m pytest tests/test_ok.py` passes.\n"
    )

    run = _validate(
        root,
        ["tests/test_ok.py"],
        include_static_checks=False,
        task_prompt=prompt,
        task_acceptance_enabled=True,
    )

    [result] = run.task_acceptance["results"]
    assert result["executed_command"] == run.selection.command
    assert "covered_by" not in result
    assert result["executed"] is False
    assert result["infrastructure_failure"] == "process_start_failure"
    assert [f.rule_id for f in run.findings] == [
        "focused_pytest_infrastructure_failure",
        "task_acceptance_pytest_infrastructure_failure",
    ]


@pytest.mark.parametrize("kind, errno_name", START_FAILURES)
def test_static_check_start_failures_keep_source_identity(tmp_path, kind, errno_name):
    root = _project(tmp_path, kind, style_gates=True)

    run = _validate(root, ["mod.py"], include_static_checks=True)

    assert run.selection.command == ""
    assert [command.split()[2] for command in run.commands_run] == [
        "compileall",
        "black",
        "flake8",
    ]
    assert [f.rule_id for f in run.findings] == [
        "compileall_infrastructure_failure",
        "black_infrastructure_failure",
        "flake8_infrastructure_failure",
    ]
    for finding, command in zip(run.findings, run.commands_run):
        _assert_start_failure(
            finding,
            rule_id=finding.rule_id,
            source=finding.rule_id.removesuffix("_infrastructure_failure"),
            errno_name=errno_name,
        )
        assert finding.evidence["command"] == command
        assert finding.evidence["paths"] == ["mod.py"]


def test_git_diff_check_start_failure_is_distinct_from_diff_failure(
    tmp_path, monkeypatch
):
    root = _project(tmp_path, "ok")
    _git_init(root)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    # git is resolved through PATH; an empty PATH makes it unstartable.
    monkeypatch.setenv("PATH", str(empty_bin))

    run = _validate(root, ["README.md"], include_static_checks=True)

    assert run.commands_run == ("git diff --check -- README.md",)
    [finding] = run.findings
    _assert_start_failure(
        finding,
        rule_id="git_diff_check_infrastructure_failure",
        source="git_diff_check",
        errno_name="ENOENT",
    )
    assert finding.evidence["command"] == "git diff --check -- README.md"
    assert finding.evidence["paths"] == ["README.md"]


def test_git_diff_check_real_whitespace_failure_is_advisory(tmp_path):
    root = _project(tmp_path, "ok")
    _git_init(root)
    (root / "README.md").write_text("trailing   \n", encoding="utf-8")

    run = _validate(root, ["README.md"], include_static_checks=True)

    [finding] = run.findings
    assert finding.rule_id == "candidate_diff_check_whitespace_advisory"
    assert (finding.category, finding.repairable) == ("static", False)
    assert finding.evidence["returncode"] not in (0, None)


def test_working_runners_are_compatibility_control(tmp_path):
    root = _project(tmp_path, "ok")
    _git_init(root)

    run = _validate(
        root,
        ["tests/test_ok.py", "mod.py"],
        include_static_checks=True,
        task_prompt=ACCEPTANCE_PROMPT,
        task_acceptance_enabled=True,
    )

    assert run.findings == ()
    assert len(run.commands_run) == 4
    assert [r["outcome"] for r in run.task_acceptance["results"]] == ["passed"]


@pytest.mark.parametrize(
    "marker", ["pytest", "compileall", "git"], ids=["focused", "static", "diff"]
)
def test_unexpected_runner_errors_are_not_converted(tmp_path, monkeypatch, marker):
    root = _project(tmp_path, "ok")
    _git_init(root)
    real_run = subprocess.run

    def _run(argv, *args, **kwargs):
        if marker in argv:
            raise RuntimeError("internal defect")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(candidate_checks.subprocess, "run", _run)
    with pytest.raises(RuntimeError, match="internal defect"):
        _validate(root, ["tests/test_ok.py", "mod.py"], include_static_checks=True)


def test_full_validator_with_broken_interpreter_rejects(tmp_path):
    root = _project(tmp_path, "missing_interpreter")
    _git_init(root)
    files = ["tests/test_ok.py", "mod.py"]

    verdict = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=[{"step_number": 1, "description": "x", "expected_files": files}],
        task_prompt=ACCEPTANCE_PROMPT,
        execution_profile="full_lifecycle",
        completion_evidence={
            "candidate_delta_required": True,
            "run_candidate_checks": True,
            "include_static_checks": True,
            "run_task_acceptance_checks": True,
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": files,
            "change_set": {
                "added_files": [],
                "modified_files": files,
                "deleted_files": [],
            },
        },
    )

    assert verdict.status == "rejected"
    rule_ids = [f.rule_id for f in verdict.findings]
    for rule_id in (
        "focused_pytest_infrastructure_failure",
        "task_acceptance_pytest_infrastructure_failure",
        "compileall_infrastructure_failure",
    ):
        assert rule_id in rule_ids
    assert "Focused candidate pytest could not be started" in verdict.reasons
    [acceptance] = verdict.details["task_acceptance_verification"]["results"]
    assert acceptance["infrastructure_failure"] == "process_start_failure"


# --- F-02: temporary-directory cleanup after a completed run -----------------


def _cleanup_fails_after_removal(monkeypatch) -> list[str]:
    """Make removal of the runner's pycache dir fail with EBUSY.

    Only public ``os.rmdir`` is patched; shutil.rmtree and TemporaryDirectory's
    own cleanup handler decide whether the error propagates.  Private tempfile
    internals differ between CPython builds (e.g. distro-patched stdlib).
    """

    real_rmdir = os.rmdir
    busy: list[str] = []

    def _rmdir(path, *args, **kwargs):
        if os.path.basename(path).startswith("candidate-validation-pycache-"):
            busy.append(os.fspath(path))
            raise OSError(errno.EBUSY, "Device or resource busy", path)
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", _rmdir)
    return busy


def test_cleanup_failure_keeps_completed_acceptance_result(tmp_path, monkeypatch):
    root = _project(tmp_path, "ok")
    busy = _cleanup_fails_after_removal(monkeypatch)

    acceptance, findings, _ = _run_acceptance(root)
    monkeypatch.undo()
    for path in busy:
        os.rmdir(path)

    assert busy, "cleanup failure was not exercised"
    [result] = acceptance["results"]
    assert (result["executed"], result["returncode"]) == (True, 0)
    assert result["outcome"] == "passed"
    assert findings == []


def test_tempdir_creation_failure_is_still_a_start_failure(tmp_path, monkeypatch):
    root = _project(tmp_path, "ok")

    def _mkdtemp(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp)

    run = _validate(root, ["tests/test_ok.py"], include_static_checks=False)

    [finding] = run.findings
    _assert_start_failure(
        finding,
        rule_id="focused_pytest_infrastructure_failure",
        source="pytest",
        errno_name="EACCES",
    )


# P51-CORE-40: under C2, an admitted optional style gate the Sandbox cannot run
# is recorded as not executed instead of an infrastructure failure. The real
# admission and refusal code runs; only the Gateway transport is replaced.


class _FakeGateway:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def execute_pytest(self, context, args, project_dir, timeout, tool="pytest"):
        from app.services.sandbox_bridge.contract import ExecutionResult

        self.calls.append((tool, list(args)))
        if isinstance(self.outcome, str):
            return sandbox_gateway.SandboxGatewayOutcome(
                accepted=False, reason=self.outcome
            )
        status = "SUCCESS" if self.outcome == 0 else "EXECUTION_FAILED"
        return sandbox_gateway.SandboxGatewayOutcome(
            accepted=True,
            result=ExecutionResult("t", status, self.outcome, "", "SyntaxError"),
        )


@pytest.fixture
def c2_route(monkeypatch):
    def install(outcome=0, *, context=True):
        gateway = _FakeGateway(outcome)
        monkeypatch.setattr(sandbox_gateway, "sandbox_c2_mode_enabled", lambda: True)
        monkeypatch.setattr(
            sandbox_gateway,
            "current_sandbox_execution_context",
            lambda: (
                sandbox_gateway.SandboxExecutionContext(None, 1, 1, 1, None)
                if context
                else None
            ),
        )
        monkeypatch.setattr(
            sandbox_gateway.SandboxExecutionGateway,
            "from_environment",
            classmethod(lambda cls: gateway),
        )
        return gateway

    return install


def _gate_project(tmp_path: Path, *, black=False, flake8=False) -> Path:
    root = _project(tmp_path, "ok")
    if black:
        (root / "pyproject.toml").write_text("[tool.black]\n", encoding="utf-8")
    if flake8:
        (root / "tox.ini").write_text("[flake8]\nmax-line-length = 99\n")
    return root


@pytest.mark.parametrize(
    "gate, source",
    [("flake8", "tox.ini:[flake8]"), ("black", "pyproject.toml:[tool.black]")],
)
def test_c2_unsupported_optional_gate_is_not_executed_not_failed(
    tmp_path, c2_route, gate, source
):
    gateway = c2_route(0)
    root = _gate_project(tmp_path, **{gate: True})

    run = _validate(root, ["mod.py"], include_static_checks=True)

    [finding] = run.findings
    assert finding.rule_id == f"{gate}_not_executed_under_containment"
    assert (finding.source, finding.category) == (gate, "static")
    assert (finding.severity, finding.repairable) == ("warning", False)
    assert finding.evidence["execution_status"] == "not_executed"
    assert finding.evidence["policy_source"] == source
    assert finding.evidence["capability_reason"] == (
        "sandbox_gateway_unsupported_operation"
    )
    # Never dispatched, never listed as run; the supported check still runs.
    assert [command.split()[2] for command in run.commands_run] == ["compileall"]
    assert gateway.calls == [("compileall", ["mod.py"])]


def test_c2_supported_check_failure_keeps_its_classification(tmp_path, c2_route):
    c2_route(1)
    root = _gate_project(tmp_path, flake8=True)

    run = _validate(root, ["mod.py"], include_static_checks=True)

    assert [(f.rule_id, f.severity, f.repairable) for f in run.findings] == [
        ("candidate_python_compile_failed", "error", True),
        ("flake8_not_executed_under_containment", "warning", False),
    ]


@pytest.mark.parametrize(
    "outcome, context",
    [
        # A Gateway refusal, and a missing trusted execution context.
        ("launcher_authentication_failed", True),
        (0, False),
    ],
)
def test_c2_unexpected_refusal_of_supported_check_stays_fail_closed(
    tmp_path, c2_route, outcome, context
):
    c2_route(outcome, context=context)
    root = _gate_project(tmp_path, flake8=True)

    run = _validate(root, ["mod.py"], include_static_checks=True)

    compile_finding, gate_finding = run.findings
    assert compile_finding.rule_id == "compileall_infrastructure_failure"
    assert (compile_finding.severity, compile_finding.category) == (
        "error",
        "infrastructure",
    )
    assert compile_finding.repairable is False
    assert compile_finding.evidence["infrastructure_failure"] == (
        "process_start_failure"
    )
    assert gate_finding.rule_id == "flake8_not_executed_under_containment"


@pytest.mark.parametrize(
    "severity, status", [("standard", "warning"), ("high", "rejected")]
)
def test_c2_not_executed_gate_requires_review_and_strict_policy_rejects(
    tmp_path, c2_route, severity, status
):
    c2_route(0)
    root = _gate_project(tmp_path, flake8=True)
    _git_init(root)
    snapshot = tmp_path / "pre-run"
    shutil.copytree(
        root, snapshot, symlinks=True, ignore=shutil.ignore_patterns(".git")
    )
    (root / "mod.py").write_text("X = 1\nY = 2\n", encoding="utf-8")
    files = ["mod.py"]
    check = "python -m pytest -q tests/test_ok.py"

    verdict = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=[
            {"step_number": 1, "description": "Add Y", "expected_files": files},
            {"step_number": 2, "description": "Test", "verification": check},
        ],
        task_prompt="Add a constant Y = 2 to mod.py.",
        execution_profile="full_lifecycle",
        validation_severity=severity,
        completion_evidence={
            "candidate_delta_required": True,
            "run_candidate_checks": True,
            "include_static_checks": True,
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

    assert verdict.status == status, verdict.reasons
    assert "flake8_not_executed_under_containment" in [
        f.rule_id for f in verdict.findings
    ]
    evidence = verdict.details["validation_evidence"]
    # Missing verification never releases automatic promotion.
    assert evidence["verification_insufficient"] is True
    assert evidence["task_behavior_verification"]["status"] != "environment_blocked"
    assert evidence["task_behavior_verification"]["checks_not_executed"] == ["flake8"]
    assert verdict.details["candidate_static_policy"]["flake8"]["admitted"] is True
