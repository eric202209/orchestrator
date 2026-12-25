"""A project whose tests cannot start costs no model request."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models import LogEntry, Project, Session, Task
from app.services.orchestration.execution import sandbox_gateway
from app.services.orchestration.lifecycle.terminal_handoff import (
    terminal_attempt_handoff_from_planning_result,
)
from app.services.orchestration.phases import planning_grounding_integration as prepare
from app.services.orchestration.phases import planning_verification as verification
from app.services.orchestration.recovery.failure_classifier import FailureClassifier

MISSING = (
    "tests/test_money.py:1: in <module>\n    import hypothesis\n"
    "E   ModuleNotFoundError: No module named 'hypothesis'\n"
)
WITH_TESTS = "Add half_up to money.py. Add tests to tests/test_money.py."
WITHOUT_TESTS = "Rename the variable x in money.py."


@pytest.fixture
def attempt(tmp_path, db_session, monkeypatch):
    (tmp_path / "tests").mkdir()
    (tmp_path / "money.py").write_text("x = 1\n")
    (tmp_path / "tests/test_money.py").write_text("import hypothesis\n")
    project = Project(name="money", workspace_path=str(tmp_path))
    db_session.add(project)
    db_session.flush()
    task = Task(project_id=project.id, title="Money")
    session = Session(project_id=project.id, name="Money")
    db_session.add_all([task, session])
    db_session.commit()
    ctx = SimpleNamespace(
        db=db_session,
        prompt=WITH_TESTS,
        task_id=task.id,
        session=session,
        session_id=session.id,
        task_execution_id=901,
        intent_mode="default",
        emit_live=lambda *a, **k: None,
        orchestration_state=SimpleNamespace(
            project_dir=str(tmp_path), status=None, abort_reason=None
        ),
        planner_source_materialization=SimpleNamespace(available=True),
    )
    runs = []

    def collect(_context, tool, args, project_dir, _timeout, **_kwargs):
        runs.append([tool, *args])
        if isinstance(ctx.result, str):
            raise OSError(f"sandbox_gateway_refused:{ctx.result}")
        return ctx.result

    ctx.result, ctx.runs = (2, MISSING), runs
    monkeypatch.setattr(sandbox_gateway, "sandbox_c2_mode_enabled", lambda: True)
    monkeypatch.setattr(sandbox_gateway, "run_contained_tool", collect)
    monkeypatch.setattr(
        verification, "_original_project_dir", lambda _ctx, directory: directory
    )
    return ctx


def _prepare(ctx):
    seen = SimpleNamespace(discovery=0, failures=[])

    def discovery(**_kwargs):
        seen.discovery += 1

    result = prepare.prepare_planning_source_context(
        ctx=ctx,
        planning_timeout_seconds=1,
        extract_structured_text=str,
        planner_service=None,
        emit_phase_event=lambda *a, **k: None,
        materialize=None,
        finalize_failure=lambda **kwargs: seen.failures.append(kwargs),
        prepare_discovery=discovery,
    )
    return result, seen


def test_required_tests_that_cannot_start_stop_before_any_request(attempt):
    result, seen = _prepare(attempt)

    assert result["reason"].startswith("verification_unsupported_operation: ")
    handoff = terminal_attempt_handoff_from_planning_result(
        result,
        session_id=1,
        task_execution_id=2,
        expected_session_instance_id=None,
    )
    event = FailureClassifier.classify(handoff)
    assert event.failure_class == "discovery_terminal_failure"
    assert seen.discovery == 0
    assert "sandbox_module_unavailable:hypothesis" in seen.failures[0]["failure_reason"]
    assert "No model request was made" in seen.failures[0]["failure_reason"]
    assert "hypothesis: the project has no .venv" in seen.failures[0]["failure_reason"]
    assert attempt.runs == [["pytest", "-qq", "--collect-only", "tests/test_money.py"]]


@pytest.mark.parametrize(
    "result",
    [(0, "1 test collected"), (2, "E   SyntaxError: invalid syntax\n"), (None, "")],
)
def test_other_results_continue(attempt, result):
    attempt.result = result
    assert _prepare(attempt)[1].discovery == 1


def test_pytest_that_stops_on_the_unchanged_project_stops_the_attempt(attempt):
    attempt.prompt = "Add half_up to money.py. Add tests for it."
    attempt.result = (
        3,
        "INTERNALERROR> Traceback (most recent call last):\n"
        "INTERNALERROR> pytest.PytestConfigWarning: Unknown config option: x_mode\n"
        "\nno tests ran in 0.02s\n",
    )
    _result, seen = _prepare(attempt)

    assert seen.discovery == 0
    reason = seen.failures[0]["failure_reason"]
    assert "Unknown config option: x_mode" in reason
    assert "requirements name it" in reason

    attempt.result = (3, "")
    assert _prepare(attempt)[1].discovery == 1


STARTUP = (
    "Traceback (most recent call last):\n"
    '  File "money.py", line 1, in <module>\n    import crypto\n'
    "{}"
    "\nDuring handling of the above exception, another exception occurred:\n\n"
    "pytest.PytestConfigWarning: Failed to import filter module 'money'\n"
)


@pytest.mark.parametrize(
    "error, expected",
    [
        (
            '  File ".sandbox-deps/crypto/errors.py", line 9, in <module>\n'
            "    from crypto._rust import errors\n"
            "ImportError: cannot import name 'errors' from 'crypto._rust'\n",
            "sandbox_module_unavailable:crypto",
        ),
        ("NameError: name 'y' is not defined\n", "Failed to import filter module"),
    ],
)
def test_pytest_that_ends_while_starting_stops_the_attempt(attempt, error, expected):
    attempt.result = (1, STARTUP.format(error))
    _result, seen = _prepare(attempt)
    assert seen.discovery == 0
    assert expected in seen.failures[0]["failure_reason"]


@pytest.mark.parametrize(
    "refusal, requests", [("snapshot_too_large", 0), ("host_unavailable", 1)]
)
def test_only_a_refusal_of_the_project_itself_stops(attempt, refusal, requests):
    attempt.result = refusal
    assert _prepare(attempt)[1].discovery == requests


def test_a_file_the_task_does_not_name_does_not_stop_it(attempt):
    attempt.prompt = "Add half_up to money.py. Add tests for it."
    assert _prepare(attempt)[1].discovery == 1
    attempt.result = (4, MISSING)
    assert _prepare(attempt)[1].discovery == 0


def test_a_task_without_test_work_stops_only_after_it_ended_this_way(attempt):
    attempt.prompt = WITHOUT_TESTS
    attempt.result = (4, MISSING)
    assert _prepare(attempt)[1].discovery == 1
    assert attempt.runs == []

    attempt.db.add(
        LogEntry(
            task_id=attempt.task_id,
            session_id=attempt.session_id,
            level="ERROR",
            message="cannot run (sandbox_module_unavailable:hypothesis)",
        )
    )
    attempt.db.commit()
    assert _prepare(attempt)[1].discovery == 0


REPORT = (
    "tests/test_money.py::test_a {} [100%]\n"
    "=========================== short test summary info ===========\n"
    "FAILED tests/test_money.py::test_a - FileNotFoundError: rates.csv\n"
    "============================== {} in 0.20s ====================\n"
)


@pytest.mark.parametrize(
    "left_out, passing, requests",
    [(["rates.csv"], False, 0), (["rates.csv"], True, 1), ([], False, 1)],
)
def test_tests_that_need_files_left_out_stop_the_attempt(
    attempt, monkeypatch, left_out, passing, requests
):
    monkeypatch.setattr(sandbox_gateway, "unsent_project_files", lambda _p: left_out)
    failed = REPORT.format("FAILED", "1 failed")
    if passing:
        failed = "tests/test_money.py::test_b PASSED [ 50%]\n" + REPORT.format(
            "FAILED", "1 failed, 1 passed"
        )

    def run(_context, _tool, args, *_rest, **_kwargs):
        return (0, "2 tests") if "--collect-only" in args else (1, failed)

    monkeypatch.setattr(sandbox_gateway, "run_contained_tool", run)
    _result, seen = _prepare(attempt)
    assert seen.discovery == requests
    if not requests:
        assert "snapshot_too_large" in seen.failures[0]["failure_reason"]
