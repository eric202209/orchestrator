"""P46C-01-C2: route-faithful candidate whitespace check under C2 containment.

TE 412 (P46C-01-R2): after a real-provider Plan, structured execution and
contained pytest all succeeded, Candidate Validation generated
``git diff --check`` for the git-backed Runtime Workspace. The contained route
admits only pytest/compileall, so the command was refused before it started
and the clean candidate was rejected as a non-repairable infrastructure
failure.

These tests use the production Candidate Validation producer and the
completion-validation consumer. Under the exact normal-product admission, the
real strict Launcher runs behind an executor double that never runs code. Git
is used only to build trusted fixtures and as a differential oracle on trusted
content, never against a candidate in contained mode.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.validation import candidate_checks
from app.services.orchestration.validation.validator import ValidatorService
from app.services.sandbox_bridge.contract import (
    ExecutionResult,
    decode_tool_invocation,
)
from app.tests import test_p43_product22_c2_c2b_sandbox_slice as c2b
from app.tests import test_p43_product22_c2_c3b_live_execution as c3b
from app.tests.contained_outcomes import outcomes_line

host, lifecycle = c2b.host, c2b.lifecycle
c2_env, no_network = c3b.c2_env, c3b.no_network
no_local_step_execution = c3b.no_local_step_execution

ADMISSION_ENV = "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@invalid",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
    "HOME": "/nonexistent",
}
BASE_TALLY = (
    "def transfer(piles, ballot, loser):\n"
    "    position = ballot.index(loser)\n"
    "    if position + 1 < len(ballot):\n"
    "        piles.setdefault(ballot[position + 1], []).append(ballot)\n"
)
FIXED_TALLY = (
    "def transfer(piles, ballot, loser):\n"
    "    position = ballot.index(loser)\n"
    "    for name in ballot[position + 1 :]:\n"
    "        if name in piles:\n"
    "            piles[name].append(ballot)\n"
    "            return\n"
)
BASE_TEST = (
    "from pkg.tally import transfer\n\n\n"
    "def test_transfer_to_next():\n"
    '    piles = {"B": []}\n'
    '    transfer(piles, ["A", "B"], "A")\n'
    '    assert piles["B"] == [["A", "B"]]\n'
)
ADDED_TEST = (
    "\n\ndef test_skips_eliminated():\n"
    '    piles = {"B": []}\n'
    '    transfer(piles, ["A", "C", "B"], "A")\n'
    '    assert piles["B"] == [["A", "C", "B"]]\n'
)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=False,
        capture_output=True,
        env=env,
    )


def _git_backed_candidate(tmp_path: Path) -> tuple[Path, Path]:
    """Trusted git worktree fixture plus the product's pre-run snapshot shape."""

    root = tmp_path / "runtime" / "tasks" / "193" / "1"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "tally.py").write_text(BASE_TALLY)
    (root / "tests" / "test_tally.py").write_text(BASE_TEST)
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-q", "-m", "seed").returncode == 0
    snapshot = root / ".agent" / "auto-snapshots" / "task-320-execution-1-pre-run"
    shutil.copytree(root, snapshot, ignore=shutil.ignore_patterns(".git", ".agent"))
    return root.resolve(), snapshot.resolve()


PASSED_OUTPUT = "1 passed in 0.01s\n" + outcomes_line(
    ["tests/test_tally.py::test_skips_eliminated"]
)


@pytest.fixture
def contained(lifecycle, host, monkeypatch):
    """Exact normal-product admission, real strict Launcher, executor double."""

    _, db = lifecycle
    session, task, _link, execution = c2b._claimed_attempt(db)
    context = c2b._context(db, session, task, execution)
    seen: list[tuple[str, list[str]]] = []

    def executor(request, _cancel):
        seen.append(decode_tool_invocation(request.code))
        return ExecutionResult(
            request.request_id, "SUCCESS", 0, PASSED_OUTPUT, "", duration=0.1
        )

    host(executor)
    # ``host`` selects the disposable evaluator; TE 412 ran the normal product.
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_ENVIRONMENT", raising=False)
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(ADMISSION_ENV, "normal-product-gateway-v1")
    monkeypatch.setenv("EXECUTION_ENABLED", "true")
    assert sandbox_gateway.sandbox_c2_mode_enabled() is True
    return context, seen


class _NoProcess:
    """Any process creation during candidate validation is a failure."""

    def __init__(self, monkeypatch):
        self.calls: list = []
        calls = self.calls

        def forbidden(self_, args, *a, **kw):
            calls.append(args)
            raise AssertionError(f"local process attempted: {args!r}")

        monkeypatch.setattr(subprocess.Popen, "__init__", forbidden)


def _completion(root: Path, snapshot: Path, modified: list[str], **evidence):
    return ValidatorService.validate_task_completion(
        project_dir=root,
        plan=[
            {
                "step_number": 1,
                "description": "Fix transfer",
                "expected_files": ["pkg/tally.py"],
            },
            {
                "step_number": 2,
                "description": "Add regression test",
                "expected_files": ["tests/test_tally.py"],
            },
            {
                "step_number": 3,
                "description": "Run tests",
                "verification": "python -m pytest -q tests",
            },
        ],
        task_prompt="Fix the transfer defect and add regression tests.",
        execution_profile="full_lifecycle",
        completion_evidence={
            **evidence,
            "candidate_delta_required": True,
            "run_candidate_checks": True,
            "include_static_checks": True,
            "summary_generated": True,
            "execution_results_count": 3,
            "reported_changed_files": modified,
            "change_set": {
                "added_files": [],
                "modified_files": modified,
                "deleted_files": [],
                "snapshot_path": str(snapshot),
                "snapshot_exists": True,
            },
        },
    )


def test_te412_clean_git_candidate_is_not_rejected_by_unsupported_command(
    contained, tmp_path, monkeypatch
):
    context, seen = contained
    root, snapshot = _git_backed_candidate(tmp_path)
    (root / "pkg" / "tally.py").write_text(FIXED_TALLY)
    (root / "tests" / "test_tally.py").write_text(BASE_TEST + ADDED_TEST)
    spy = _NoProcess(monkeypatch)

    with sandbox_gateway.bound_sandbox_execution_context(context):
        verdict = _completion(root, snapshot, ["pkg/tally.py", "tests/test_tally.py"])

    assert spy.calls == []
    assert not [f for f in verdict.findings if f.source == "git_diff_check"]
    assert "Candidate-scoped git diff check could not be started" not in (
        verdict.reasons
    )
    assert verdict.status == "accepted", (verdict.status, verdict.reasons)
    # Only admitted tool forms reached the Launcher; git never did.
    assert {tool for tool, _ in seen} <= {"pytest", "compileall"}
    assert seen
    # The generated test also ran on the unfixed baseline, through the same
    # admission: the same command, one more time as a compact report.
    observed = verdict.details["validation_evidence"]["task_behavior_verification"][
        "generated_test_baseline"
    ]
    assert observed["status"] == "passes_on_baseline"  # the double always passes
    assert observed["generated_tests"] == ["tests/test_tally.py::test_skips_eliminated"]
    focused = [args for tool, args in seen if tool == "pytest"]
    own = [
        [arg for arg in args if "faulthandler_timeout" not in arg] for args in focused
    ]
    # P51-VERIFY-56: and once on a copy, to see which changed lines it runs.
    assert own == [
        own[0],
        [*sandbox_gateway._OUTCOME_OPTIONS, "-p", "sandbox_outcome_report", *own[0]],
        ["-p", "sandbox_line_recorder", *own[0]],
    ]


def test_contained_checks_are_reused_only_for_an_identical_candidate(
    contained, tmp_path
):
    context, seen = contained
    root, snapshot = _git_backed_candidate(tmp_path)
    (root / "pkg" / "tally.py").write_text(FIXED_TALLY)
    cache: dict = {}

    def complete(**evidence):
        before = len(seen)
        with sandbox_gateway.bound_sandbox_execution_context(context):
            verdict = _completion(root, snapshot, ["pkg/tally.py"], **evidence)
        assert verdict.status == "accepted", verdict.reasons
        return len(seen) - before, verdict.details

    ran, first = complete(candidate_results_cache=cache)
    # P51-VERIFY-56: one more run observes which changed lines the tests run.
    assert ran - 1 == len(first["candidate_commands"]) > 0
    assert first["candidate_commands_reused"] == []

    ran, again = complete(candidate_results_cache=cache)
    assert ran == 0
    assert again["candidate_commands_reused"] == again["candidate_commands"]
    assert again["candidate_commands"] == first["candidate_commands"]

    # Any changed byte, and any other Completion, runs the checks again.
    (root / "pkg" / "tally.py").write_text(FIXED_TALLY + "\nEXTRA = 1\n")
    ran, changed = complete(candidate_results_cache=cache)
    assert ran - 1 == len(changed["candidate_commands"])
    assert changed["candidate_commands_reused"] == []
    assert complete()[0] == ran


def test_new_tests_that_wait_forever_on_the_original_are_observed_once(
    contained, tmp_path, monkeypatch
):
    context, _seen = contained
    root, snapshot = _git_backed_candidate(tmp_path)
    (root / "pkg" / "tally.py").write_text(FIXED_TALLY)
    (root / "tests" / "test_tally.py").write_text(BASE_TEST + ADDED_TEST)
    execute, waited = candidate_checks._execute_command, []

    def never_ends_there(
        *, project_dir, command, timeout_seconds, report_outcomes=False
    ):
        if report_outcomes:
            waited.append(timeout_seconds)
            return None, ""
        return execute(
            project_dir=project_dir, command=command, timeout_seconds=timeout_seconds
        )

    monkeypatch.setattr(candidate_checks, "_execute_command", never_ends_there)
    cache: dict = {}
    with sandbox_gateway.bound_sandbox_execution_context(context):
        for _validation in range(2):
            _completion(
                root,
                snapshot,
                ["pkg/tally.py", "tests/test_tally.py"],
                candidate_results_cache=cache,
            )
    # Once for both validations, and not for the whole limit of a check.
    assert waited == [15]


def test_contained_new_trailing_whitespace_is_an_advisory_finding(
    contained, tmp_path, monkeypatch
):
    context, seen = contained
    root, snapshot = _git_backed_candidate(tmp_path)
    (root / "pkg" / "tally.py").write_text(
        FIXED_TALLY.replace("return\n", "return  \n")
    )
    spy = _NoProcess(monkeypatch)

    with sandbox_gateway.bound_sandbox_execution_context(context):
        verdict = _completion(root, snapshot, ["pkg/tally.py"])

    assert spy.calls == []
    [finding] = [f for f in verdict.findings if f.source == "git_diff_check"]
    assert finding.rule_id == "candidate_diff_check_whitespace_advisory"
    assert (finding.category, finding.severity) == ("static", "warning")
    assert (finding.attribution, finding.repairable) == ("candidate_introduced", False)
    assert "pkg/tally.py:6: trailing whitespace." in finding.evidence["output"]
    assert verdict.status == "accepted"
    assert {tool for tool, _ in seen} <= {"pytest", "compileall"}


# --- Completion consumer through the real Worker body (git-backed project) ---


def _te412_shaped_plan() -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "Fix transfer through eliminated candidates.",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "pkg/tally.py",
                    "old": BASE_TALLY.split("\n", 2)[2],
                    "new": FIXED_TALLY.split("\n", 2)[2],
                }
            ],
            "commands": [],
            "verification": None,
            "rollback": None,
            "expected_files": ["pkg/tally.py"],
        },
        {
            "step_number": 2,
            "description": "Add a regression test.",
            "ops": [
                {
                    "op": "append_file",
                    "path": "tests/test_tally.py",
                    "content": ADDED_TEST,
                }
            ],
            "commands": [],
            "verification": None,
            "rollback": None,
            "expected_files": ["tests/test_tally.py"],
        },
        {
            "step_number": 3,
            "description": "Run the tests.",
            "commands": ["python -m pytest -q tests"],
            "verification": "python -m pytest -q tests",
            "rollback": None,
            "expected_files": [],
        },
    ]


def _submit_git_backed(
    db_factory,
    plan,
    *,
    description="Fix the transfer defect and add regression tests.",
    files=None,
):
    from app.api.v1.endpoints.projects import create_project
    from app.api.v1.endpoints.sessions import create_session
    from app.api.v1.endpoints.tasks import create_task
    from app.models import Project, User
    from app.schemas import ProjectCreate, SessionCreate, TaskCreate
    from app.services.session.session_runtime_service import queue_task_for_session
    from app.services.workspace.project_isolation_service import (
        resolve_project_workspace_path,
    )

    db = db_factory()
    try:
        user = User(email="c2@disposable.invalid", hashed_password="!", is_active=True)
        db.add(user)
        db.commit()
        db.refresh(user)
        project = create_project(
            ProjectCreate(name="pollcount-c2", workspace_path="pollcount-c2"),
            db=db,
            current_user=user,
        )
        workspace = Path(
            resolve_project_workspace_path(
                db.get(Project, project.id).workspace_path, project.name, db=db
            )
        )
        (workspace / "pkg").mkdir(parents=True, exist_ok=True)
        (workspace / "tests").mkdir(exist_ok=True)
        (workspace / "pkg" / "__init__.py").write_text("")
        (workspace / "pkg" / "tally.py").write_text(BASE_TALLY)
        (workspace / "tests" / "test_tally.py").write_text(BASE_TEST)
        for path, content in (files or {}).items():
            (workspace / path).write_text(content)
        assert _git(workspace, "init", "-q").returncode == 0
        assert _git(workspace, "add", "-A").returncode == 0
        assert _git(workspace, "commit", "-q", "-m", "seed").returncode == 0
        seed = {
            rel: (workspace / rel).read_bytes()
            for rel in ("pkg/tally.py", "tests/test_tally.py")
        }
        task = create_task(
            TaskCreate(
                project_id=project.id,
                title="pollcount transfer defect",
                description=description,
                execution_profile="full_lifecycle",
                steps=json.dumps(plan) if plan else None,
            ),
            db=db,
            current_user=user,
        )
        session = create_session(
            SessionCreate(
                project_id=project.id, name="C2 offline", execution_mode="manual"
            ),
            db=db,
            current_user=user,
        )
        queued = queue_task_for_session(db, session, task.id, timeout_seconds=300)
        return {
            "task_id": task.id,
            "workspace": workspace,
            "seed": seed,
            "task_execution_id": queued.get("task_execution_id"),
        }
    finally:
        db.close()


def test_git_backed_contained_candidate_reaches_review_hold(
    c2_env,
    host,
    no_network,
    no_local_step_execution,
    monkeypatch,
    db_session_factory,
):
    from app.config import settings
    from app.models import Task, TaskExecution, TaskExecutionChangeSet, TaskStatus
    from app.tasks import worker

    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", 65536)
    tools: list[tuple[str, list[str]]] = []

    def executor(request, _cancel):
        tools.append(decode_tool_invocation(request.code))
        return ExecutionResult(
            request.request_id, "SUCCESS", 0, "2 passed", "", duration=0.1
        )

    deliveries = c3b._eager_delivery(
        monkeypatch, db_session_factory, lambda: host(executor)
    )
    monkeypatch.setattr(
        worker,
        "_execute_planning_phase",
        lambda *a, **k: pytest.fail("Planning must not run for the stored plan"),
    )

    submitted = _submit_git_backed(db_session_factory, _te412_shaped_plan())

    assert len(deliveries) == 1
    db = db_session_factory()
    try:
        execution = db.get(TaskExecution, submitted["task_execution_id"])
        task = db.get(Task, submitted["task_id"])
        assert execution.status is TaskStatus.DONE, (task.error_message,)
        assert db.query(TaskExecution).count() == 1  # no retry, no second attempt
        change_set = (
            db.query(TaskExecutionChangeSet)
            .filter_by(task_execution_id=execution.id)
            .one()
        )
        held = (change_set.disposition, change_set.review_decision)
        modified = sorted(change_set.modified_files or [])
    finally:
        db.close()
    assert no_network == []
    # The Runtime Workspace was a real git worktree: the diff check ran in
    # process; only admitted tools reached the Launcher, never git.
    assert {tool for tool, _ in tools} == {"pytest", "compileall"}
    assert held[0] == "captured" and held[1]["outcome"] == "hold_for_review", held
    assert modified == ["pkg/tally.py", "tests/test_tally.py"]
    for rel, data in submitted["seed"].items():  # never promoted
        assert (submitted["workspace"] / rel).read_bytes() == data


# --- Semantics: git's default ``diff --check`` rules on inert bytes ----------

from app.services.orchestration.validation import path_authority  # noqa: E402

# (before, after, expected git 2.43 ``diff --check -- f`` output lines)
SEMANTIC_CASES = {
    "clean_modify": (b"a\nb\nc\n", b"a\nB\nc\n", []),
    "new_trailing_space": (
        b"a\nb\n",
        b"a\nb  \n",
        ["f:2: trailing whitespace.", "+b  "],
    ),
    "unchanged_preexisting_trailing": (b"x  \ny\n", b"x  \nY\n", []),
    "space_before_tab": (
        b"a\n",
        b"a\n \tb\n",
        ["f:2: space before tab in indent.", "+ \tb"],
    ),
    "tab_then_space_is_clean": (b"a\n", b"a\n\t  b\n", []),
    "both_whitespace_errors": (
        b"a\n",
        b"a\n \tb \n",
        ["f:2: trailing whitespace, space before tab in indent.", "+ \tb "],
    ),
    "conflict_markers": (
        b"a\n",
        b"a\n<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n",
        [
            "f:2: leftover conflict marker",
            "f:4: leftover conflict marker",
            "f:6: leftover conflict marker",
        ],
    ),
    "marker_like_lines_are_clean": (b"a\n", b"a\n=======x\n<<<<<<\n", []),
    "unterminated_marker": (b"a\n", b"a\n=======", ["f:2: leftover conflict marker"]),
    "new_blank_at_eof": (b"a\n", b"a\n\n\n", ["f:2: new blank line at EOF."]),
    "kept_blank_at_eof": (b"a\n\n", b"b\n\n", []),
    "whitespace_only_line_at_eof": (
        b"a\n",
        b"a\n   \n",
        ["f:2: trailing whitespace.", "+   ", "f:2: new blank line at EOF."],
    ),
    "crlf_added": (b"a\n", b"a\nb\r\n", ["f:2: trailing whitespace.", "+b\r"]),
    "binary_postimage_skipped": (b"a\n", b"a \n\0\n", []),
    "binary_preimage_still_checked": (
        b"\0a\n",
        b"a  \n",
        ["f:1: trailing whitespace.", "+a  "],
    ),
    "moved_preexisting_defect": (
        b"x  \ny\nz\n",
        b"y\nz\nx  \n",
        ["f:3: trailing whitespace.", "+x  "],
    ),
}


@pytest.mark.parametrize("name", sorted(SEMANTIC_CASES))
def test_in_process_rules_match_recorded_git_output(name):
    before, after, expected = SEMANTIC_CASES[name]
    assert candidate_checks.diff_check_problems("f", before, after) == expected


@pytest.mark.skipif(shutil.which("git") is None, reason="git oracle unavailable")
def test_trusted_fixture_differential_against_git(tmp_path):
    """Live git on trusted fixtures only; never on a candidate workspace."""

    root = tmp_path / "oracle"
    root.mkdir()
    assert _git(root, "init", "-q").returncode == 0
    for name, (before, _after, _expected) in SEMANTIC_CASES.items():
        (root / name).write_bytes(before)
    assert _git(root, "add", "-A").returncode == 0
    for name, (_before, after, _expected) in SEMANTIC_CASES.items():
        (root / name).write_bytes(after)
    for name, (before, after, _expected) in SEMANTIC_CASES.items():
        result = _git(root, "-c", "color.ui=never", "diff", "--check", "--", name)
        text = result.stdout.decode("utf-8", "replace")
        git_lines = text.split("\n")[:-1] if text else []  # keep "\r"
        ours = candidate_checks.diff_check_problems(name, before, after)
        assert ours == git_lines, name
        assert (result.returncode != 0) == bool(ours), name


def test_new_defect_occurrences_are_reported_under_any_alignment():
    # Two baseline copies, three candidate copies: one is necessarily new.
    before = b"x  \ny\nx  \n"
    after = b"x  \nx  \ny\nx  \n"
    problems = candidate_checks.diff_check_problems("f", before, after)
    assert problems.count("+x  ") == 1


def test_alignment_is_bounded_only_when_a_defect_matches_the_baseline(monkeypatch):
    monkeypatch.setattr(candidate_checks, "_DIFF_CHECK_MAX_ALIGNED_LINES", 3)
    long_clean = b"".join(b"l%d\n" % i for i in range(10))
    assert candidate_checks.diff_check_problems("f", long_clean, long_clean + b"z \n")
    with pytest.raises(candidate_checks._DiffCheckInputError):
        candidate_checks.diff_check_problems(
            "f", long_clean + b"x \n", b"x \n" + long_clean
        )


# --- Input boundaries in contained mode ---------------------------------------


def _contained_check(tmp_path, monkeypatch, mutate, paths, **change):
    root, snapshot = _git_backed_candidate(tmp_path)
    mutate(root)
    monkeypatch.setattr(
        "app.services.orchestration.execution.sandbox_gateway."
        "sandbox_c2_mode_enabled",
        lambda: True,
    )
    spy = _NoProcess(monkeypatch)
    change_set = {"snapshot_path": str(snapshot), **change}
    finding = candidate_checks._in_process_diff_check(
        project_dir=root, change_set=change_set, paths=paths
    )
    assert spy.calls == []
    return finding


def _assert_not_performed(finding, reason):
    assert finding.rule_id == "git_diff_check_infrastructure_failure"
    assert (finding.category, finding.attribution) == ("infrastructure", "unknown")
    assert finding.repairable is False
    assert finding.message == "Candidate-scoped git diff check could not be performed"
    assert finding.evidence["infrastructure_failure"] == reason
    assert finding.evidence["check"] == "in_process_diff_check"
    assert "command" not in finding.evidence  # nothing was executed


def test_new_file_is_untracked_and_not_checked_like_git(tmp_path, monkeypatch):
    def mutate(root):
        (root / "pkg" / "new.py").write_text("x = 1  \n")

    assert _contained_check(tmp_path, monkeypatch, mutate, ["pkg/new.py"]) is None


def test_deleted_file_adds_nothing(tmp_path, monkeypatch):
    def mutate(root):
        (root / "pkg" / "tally.py").unlink()

    assert _contained_check(tmp_path, monkeypatch, mutate, ["pkg/tally.py"]) is None


def test_binary_candidate_is_skipped_like_git(tmp_path, monkeypatch):
    def mutate(root):
        (root / "pkg" / "tally.py").write_bytes(b"x  \n\0")

    assert _contained_check(tmp_path, monkeypatch, mutate, ["pkg/tally.py"]) is None


def test_only_observed_paths_are_checked(tmp_path, monkeypatch):
    def mutate(root):
        (root / "pkg" / "tally.py").write_text(FIXED_TALLY)
        (root / "tests" / "test_tally.py").write_text(BASE_TEST + "x = 1  \n")

    assert _contained_check(tmp_path, monkeypatch, mutate, ["pkg/tally.py"]) is None


def test_symlinked_candidate_is_not_followed(tmp_path, monkeypatch):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret  \n")

    def mutate(root):
        (root / "pkg" / "tally.py").unlink()
        (root / "pkg" / "tally.py").symlink_to(outside)

    finding = _contained_check(tmp_path, monkeypatch, mutate, ["pkg/tally.py"])
    _assert_not_performed(finding, "diff_check_path_symlink")


def test_unreadable_candidate_is_not_reported_as_clean(tmp_path, monkeypatch):
    def unreadable(root, path, **kwargs):
        raise path_authority.PathObservationError("path_unreadable", "denied")

    monkeypatch.setattr(candidate_checks, "observe", unreadable)
    finding = _contained_check(tmp_path, monkeypatch, lambda root: None, ["pkg/x"])
    _assert_not_performed(finding, "path_unreadable")


def test_oversized_input_is_not_reported_as_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(path_authority, "MAX_OBSERVED_HASH_BYTES", 8)

    def mutate(root):
        (root / "pkg" / "tally.py").write_text(FIXED_TALLY)

    finding = _contained_check(tmp_path, monkeypatch, mutate, ["pkg/tally.py"])
    _assert_not_performed(finding, "diff_check_input_too_large")


def test_missing_baseline_is_not_reported_as_clean(tmp_path, monkeypatch):
    root, _snapshot = _git_backed_candidate(tmp_path)
    finding = candidate_checks._in_process_diff_check(
        project_dir=root, change_set={}, paths=["pkg/tally.py"]
    )
    _assert_not_performed(finding, "diff_check_baseline_missing")


def test_non_contained_mode_still_runs_the_existing_git_command(tmp_path, monkeypatch):
    root, snapshot = _git_backed_candidate(tmp_path)
    (root / "pkg" / "tally.py").write_text(FIXED_TALLY + "y = 2  \n")
    monkeypatch.setattr(
        "app.services.orchestration.execution.sandbox_gateway."
        "sandbox_c2_mode_enabled",
        lambda: False,
    )
    run = candidate_checks.validate_candidate_delta(
        project_dir=root,
        change_set={"modified_files": ["pkg/tally.py"], "snapshot_path": str(snapshot)},
        plan=[{"step_number": 1, "description": "x"}],
        task_prompt="Fix it.",
        timeout_seconds=60,
    )
    assert "git diff --check -- pkg/tally.py" in run.commands_run
    [finding] = [f for f in run.findings if f.source == "git_diff_check"]
    assert finding.rule_id == "candidate_diff_check_whitespace_advisory"
    assert finding.repairable is False
    assert finding.evidence["command"] == "git diff --check -- pkg/tally.py"
