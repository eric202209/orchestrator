"""P52-EXEC-17: files, continuation and limits of the iterative executor.

The product's API, Worker, budget and publisher are real. The model's answers
and the Launcher are scripted as in ``test_p52_exec06_iterative_executor``.
"""

# The shared fixtures are arguments of nearly every test here.
# flake8: noqa: F811

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import (
    RequestChangesIssuanceWitness,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.agents import subprocess_lifecycle
from app.services.orchestration.execution import iterative_executor, sandbox_gateway
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathGrant,
    PathGrantError,
    declare,
    paths_conflict,
)
from app.services.orchestration.validation.task_scope_authority import (
    TaskScopeAuthority,
    build_task_scope_authority,
)
from app.services.sandbox_bridge.contract import ExecutionResult
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    AREA,
    DONE,
    GOOD,
    OLD,
    TESTS,
    TEXT,
    call,
    db_session_factory,
    edit,
    lab,
    world,
)

FIXED = AREA.replace(OLD, GOOD)
OWN_TEST = (
    "from shapes.area import area\n\n\n"
    "def test_exact():\n    assert area(0.5, 0.5) == 0.25\n"
)
LOOK = call("list_files", path=".")


def create(path, content):
    return call("create_file", path=path, content=content)


ADD_TEST = create("tests/test_exact.py", OWN_TEST)


def commit(lab, **files):
    for name, text in files.items():
        path = lab.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git = ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
    for arguments in (["add", "-A", "-f"], ["commit", "-qm", "more"]):
        subprocess.run([*git, *arguments], cwd=lab.workspace, check=True)


def describe(lab, text):
    with lab.factory() as db:
        db.get(Task, lab.task_id).description = text
        db.commit()


def latest(lab):
    """The last attempt, its change, and the Task."""

    with lab.factory() as db:
        attempt = db.query(TaskExecution).order_by(TaskExecution.id.desc()).first()
        record = (
            db.query(TaskExecutionChangeSet)
            .filter_by(task_execution_id=attempt.id)
            .one_or_none()
        )
        task = db.get(Task, lab.task_id)
        return SimpleNamespace(
            id=attempt.id,
            status=attempt.status,
            category=attempt.failure_category,
            error=str(task.error_message or ""),
            change={
                kind: list(getattr(record, f"{kind}_files", None) or [])
                for kind in ("added", "modified", "deleted")
            },
            review=(record.review_decision or {}) if record else {},
        )


def accept(lab, attempt, **body):
    return lab.client.post(
        f"/api/v1/tasks/{lab.task_id}/change-set/accept",
        json={"task_execution_id": attempt, **body},
    )


def send_back(lab, monkeypatch, *answers, note="Return the exact area", hooks=None):
    """Request Changes on the last attempt, then one retry of it."""

    from app.services.agents.providers import openai_chat_adapter
    from app.tests.test_p52_exec06_iterative_executor import Model

    source = latest(lab)
    body = {"note": note, "task_execution_id": source.id}
    asked = lab.client.post(f"/api/v1/tasks/{lab.task_id}/request-changes", json=body)
    assert asked.status_code == 200, asked.text
    lab.model = Model(*answers)
    lab.model.hooks = hooks or {}
    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", lab.model.client)
    body = {
        "retry_intent": "request_changes",
        "source_task_execution_id": source.id,
        "session_id": lab.session_id,
    }
    started = lab.client.post(f"/api/v1/tasks/{lab.task_id}/retry", json=body)
    assert started.status_code == 200, started.text
    after = latest(lab)
    assert after.id != source.id
    return source, after


# ------------------------------------------------------------ files


def test_new_files_data_configuration_and_a_test_are_one_reviewed_change(lab):
    commit(
        lab,
        **{
            "pyproject.toml": '[project]\nname = "shapes"\nversion = "1"\n',
            "shapes/units.json": '{"unit": "cm"}\n',
        },
    )
    state = lab.work(
        create("shapes/round/__init__.py", ""),
        create("shapes/round/circle.py", "def circle(r):\n    return 3 * r * r\n"),
        edit("3.14159 * r * r", "3 * r * r", "shapes/round/circle.py"),
        edit('"mm"', '"cm"', "shapes/units.json"),
        edit('version = "2"', 'version = "1"', "pyproject.toml"),
        create("shapes/scratch.txt", "notes"),
        call("delete_file", path="shapes/scratch.txt"),
        [edit(), ADD_TEST],
        call("run_tests", paths=["tests"]),
        DONE,
    )
    assert state["execution"] is TaskStatus.DONE, lab.outcome
    assert "2 passed" in lab.model.seen(10)
    done = latest(lab)
    assert done.change == {
        "added": [
            "shapes/round/__init__.py",
            "shapes/round/circle.py",
            "tests/test_exact.py",
        ],
        "modified": ["pyproject.toml", "shapes/area.py", "shapes/units.json"],
        "deleted": [],
    }
    assert done.review["held_for_review"] and not done.review["publication_eligible"]
    behavior = done.review["task_behavior_verification"]
    # The new test shows the change; the older test of the same source ran too.
    assert behavior["generated_test_baseline"]["status"] == "fails_on_baseline"
    commands = " ".join(behavior["executed_commands"])
    assert "tests/test_exact.py" in commands and "tests/test_area.py" in commands

    assert not (lab.workspace / "shapes/round").exists()
    assert accept(lab, done.id).status_code == 200
    circle = lab.workspace / "shapes/round/circle.py"
    assert "3.14159" in circle.read_text()
    assert '"mm"' in (lab.workspace / "shapes/units.json").read_text()


def test_an_empty_project_gets_its_first_files(lab):
    for path in lab.workspace.iterdir():
        if path.name != ".git":
            subprocess.run(["rm", "-r", str(path)], check=True)
    commit(lab, **{"README.md": "Shapes\n"})
    state = lab.work(
        create("shapes/__init__.py", ""),
        create("shapes/area.py", FIXED),
        ADD_TEST,
        DONE,
    )
    assert state["execution"] is TaskStatus.DONE, lab.outcome
    assert accept(lab, latest(lab).id).status_code == 200
    assert (lab.workspace / "shapes/area.py").read_text() == FIXED


def test_only_a_declared_file_is_deleted_and_publishing_needs_consent(lab):
    describe(lab, TEXT + "\n\nDelete: calculator.py, test_calculator.py\n")
    state = lab.work(
        edit(),
        call("delete_file", path="shapes/__init__.py"),
        call("delete_file", path="calculator.py"),
        call("delete_file", path="test_calculator.py"),
        DONE,
    )
    assert "not deletion_authorized" in lab.model.seen(3)
    assert state["execution"] is TaskStatus.DONE, lab.outcome
    done = latest(lab)
    assert done.change["deleted"] == ["calculator.py", "test_calculator.py"]
    refused = accept(lab, done.id)
    assert (
        refused.status_code == 409 and "DELETION_CONFIRMATION_REQUIRED" in refused.text
    )
    assert (lab.workspace / "calculator.py").exists()


# ------------------------------------------------------------ tests as evidence


def test_an_original_test_keeps_its_checks(lab):
    gone = edit(
        "    area(2, 3)\n", "    assert area(2, 3) == 6\n", "tests/test_area.py"
    )
    back = edit(
        "    assert area(2, 3) == 6\n", "    area(2, 3)\n", "tests/test_area.py"
    )
    lab.work(edit(), gone, DONE, back, DONE)
    assert "may not lose checks" in lab.model.seen(4)
    assert "tests/test_area.py: Test test_area" in lab.model.seen(4)
    done = latest(lab)
    assert done.status is TaskStatus.DONE and done.change["modified"] == [
        "shapes/area.py"
    ]


def test_completion_refuses_a_weaker_original_test_by_itself(lab, monkeypatch):
    monkeypatch.setattr(
        iterative_executor._Workspace, "require_kept_tests", lambda _self: None
    )
    gone = edit(
        "    area(2, 3)\n", "    assert area(2, 3) == 6\n", "tests/test_area.py"
    )
    lab.work(edit("width + height"), gone, DONE)
    ended = latest(lab)
    assert ended.status is TaskStatus.FAILED
    assert "fewer assertions" in ended.error
    assert accept(lab, ended.id).status_code == 409


def test_a_changed_expectation_of_an_original_test_reaches_the_reviewer(lab):
    other = edit("== 5", "== 6", "tests/test_area.py")
    lab.work(edit("width + height"), other, TESTS, DONE)
    done = latest(lab)
    assert done.review["held_for_review"] and not done.review["publication_eligible"]
    behavior = done.review["task_behavior_verification"]
    assert behavior["changed_original_tests"] == ["tests/test_area.py::test_area"]
    assert "no longer show the original behavior" in behavior["limitation"]


def test_test_settings_cannot_hide_a_broken_test(lab):
    commit(lab, **{"pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-q'\n"})
    hide = edit("--deselect tests/test_area.py::test_area", "-q", "pyproject.toml")
    lab.work(edit("width + height"), hide, call("run_tests", paths=["tests"]), DONE)
    done = latest(lab)
    assert done.status is TaskStatus.FAILED
    assert "Focused candidate pytest failed" in done.error
    assert not done.review["publication_eligible"]


def test_an_own_test_that_fails_is_no_proof_against_the_change(lab):
    wrong = create("tests/test_exact.py", OWN_TEST.replace("0.25", "0.3"))
    lab.work(edit(), wrong, DONE)
    done = latest(lab)
    assert done.status is TaskStatus.DONE
    behavior = done.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == ["tests/test_exact.py::test_exact"]
    assert accept(lab, done.id).status_code == 409


# ------------------------------------------------------------ continuation


def test_a_reviewed_change_is_continued_and_needs_its_own_approval(lab, monkeypatch):
    lab.work(edit(), ADD_TEST, DONE)
    first = latest(lab)
    source, second = send_back(
        lab,
        monkeypatch,
        edit("height * width", GOOD),
        TESTS,
        DONE,
        note="Write height first. Keep everything else.",
    )
    assert second.status is TaskStatus.DONE, lab.outcome
    first_message = lab.model.requests[0]["messages"][1]["content"]
    assert TEXT in first_message
    assert "Write height first. Keep everything else." in first_message
    assert f"+    return {GOOD}" in first_message
    assert "+++ tests/test_exact.py" in first_message
    # Everything of the first change is still there, and the correction.
    assert second.change["added"] == ["tests/test_exact.py"]
    assert (lab.workspace / "shapes/area.py").read_text() == AREA

    with lab.factory() as db:
        witness = db.query(RequestChangesIssuanceWitness).one()
        assert witness.source_task_execution_id == source.id == first.id
        scopes = db.query(TaskCheckpoint).filter_by(
            checkpoint_type="task_scope_authority"
        )
        assert [
            json.loads(row.state_snapshot)["task_execution_id"] for row in scopes
        ] == [first.id, second.id]
    # The first content can no longer be published, only the reviewed second.
    assert accept(lab, first.id).status_code == 409
    assert accept(lab, second.id).status_code == 200
    assert "height * width" in (lab.workspace / "shapes/area.py").read_text()


def test_a_finished_change_given_back_unchanged_is_no_new_candidate(lab, monkeypatch):
    lab.work(edit(), DONE)
    source, second = send_back(lab, monkeypatch, TESTS, DONE)
    assert second.status is TaskStatus.FAILED
    assert lab.outcome["reason"] == "iterative_no_effective_change"
    assert accept(lab, second.id).status_code == 409


def test_a_change_with_a_failing_own_test_is_corrected(lab, monkeypatch):
    wrong = create("tests/test_exact.py", OWN_TEST.replace("0.25", "0.3"))
    lab.work(edit(), wrong, DONE)
    right = edit("0.25", "0.3", "tests/test_exact.py")
    _, second = send_back(lab, monkeypatch, right, DONE, note="The test is wrong")
    told = lab.model.requests[0]["messages"][1]["content"]
    assert "tests that fail: tests/test_exact.py::test_exact" in told
    assert second.status is TaskStatus.DONE, lab.outcome
    assert accept(lab, second.id).status_code == 200


def test_an_exhausted_change_is_continued_to_its_end(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.work(edit(), LOOK)
    first = latest(lab)
    assert first.status is TaskStatus.FAILED
    assert accept(lab, first.id).status_code == 409
    _, second = send_back(lab, monkeypatch, DONE, note="Go on")
    told = lab.model.requests[0]["messages"][1]["content"]
    assert "The earlier attempt was not finished." in told
    assert "iterative_request_limit" in told
    assert second.status is TaskStatus.DONE, lab.outcome
    assert accept(lab, second.id).status_code == 200
    assert (lab.workspace / "shapes/area.py").read_text() == FIXED


def test_a_change_made_with_a_plan_is_continued_without_one(lab, monkeypatch):
    from app.tasks import worker

    chosen, real = settings.ITERATIVE_EXECUTOR_TASK_IDS, worker.create_agent_runtime
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_TASK_IDS", "")
    monkeypatch.setattr(worker, "create_agent_runtime", lambda *a, **k: lab.provider)
    describe(lab, "Make calculator.value return 2 instead of 1.")
    lab.run()
    planned = latest(lab)
    assert planned.change["modified"] == ["calculator.py"], lab.outcome
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_TASK_IDS", chosen)
    monkeypatch.setattr(worker, "create_agent_runtime", real)
    _, second = send_back(
        lab,
        monkeypatch,
        edit("return 1 + 1", "return 2", "calculator.py"),
        DONE,
        note="Write it as a sum",
    )
    assert second.status is TaskStatus.DONE, lab.outcome
    assert accept(lab, second.id).status_code == 200
    assert "return 1 + 1" in (lab.workspace / "calculator.py").read_text()


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        ("project_changed", "iterative_continuation_stale"),
        ("project_has_the_new_file", "iterative_continuation_stale"),
        ("record_changed", "iterative_continuation_content_mismatch"),
        ("record_lost", "iterative_continuation_content_mismatch"),
        ("scope_smaller", "iterative_continuation_outside_scope"),
    ],
)
def test_a_change_that_does_not_fit_any_more_is_refused_by_name(
    lab, monkeypatch, spoil, reason
):
    commit(lab, **{".flake8": "[flake8]\nmax-line-length = 80\n"})
    describe(lab, TEXT + "\n\nAlso raise the limit in .flake8 to 90.")
    lab.work(edit(), ADD_TEST, edit("= 90", "= 80", ".flake8"), DONE)
    first = latest(lab)
    assert first.status is TaskStatus.DONE, lab.outcome
    with lab.factory() as db:
        record = db.query(TaskExecutionChangeSet).one()
        kept = Path(
            lab.client.get(f"/api/v1/tasks/{lab.task_id}/change-set").json()[
                "change_set"
            ]["artifact_path"]
        )
        assert record.snapshot_exists
    if spoil == "project_changed":
        commit(lab, **{"shapes/area.py": AREA + "\n\nUNIT = 1\n"})
    elif spoil == "project_has_the_new_file":
        commit(lab, **{"tests/test_exact.py": "# the operator's own\n"})
    elif spoil == "record_changed":
        (kept / "shapes/area.py").write_text("EVIL = 1\n")
    elif spoil == "record_lost":
        (kept / "shapes/area.py").unlink()
    else:
        describe(lab, TEXT)
    before = {
        path: path.read_bytes()
        for path in lab.workspace.rglob("*.py")
        if path.is_file()
    }
    _, second = send_back(lab, monkeypatch, DONE)
    assert second.status is TaskStatus.FAILED
    assert lab.outcome["reason"] == reason
    assert not lab.model.requests
    assert not any(second.change.values())
    assert before == {path: path.read_bytes() for path in before}


# ------------------------------------------------------------ limits


def _kept(lab, reason):
    ended = latest(lab)
    assert ended.status is TaskStatus.FAILED
    assert lab.outcome["reason"] == ended.review["reason"] == reason
    assert ended.review["verification_insufficient"]
    assert not ended.review["publication_eligible"]
    assert "Use Request Changes" in ended.error
    assert accept(lab, ended.id).status_code == 409
    assert (lab.workspace / "shapes/area.py").read_text() == AREA
    return ended.review["task_behavior_verification"]["limitation"]


def test_the_request_limit_keeps_the_change_and_checks_it_once(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 5)
    lab.work(edit(), LOOK, call("list_files", path="shapes"), LOOK)
    assert "Passed: tests/test_area.py" in _kept(lab, "iterative_request_limit")
    assert len(lab.model.requests) == 5 and len(lab.launcher.requests) == 1
    assert "left" not in lab.model.seen(1)
    assert "[4 requests left." in lab.model.seen(2)
    assert "[1 requests left." in lab.model.seen(5)


def test_a_failed_final_check_is_said_and_not_repaired(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.work(edit("width + height"), LOOK)
    assert "Failed: tests/test_area.py" in _kept(lab, "iterative_request_limit")


def test_a_final_check_without_an_end_is_not_called_a_failure(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.launcher.execute = lambda request: ExecutionResult(
        request.request_id, "TIMEOUT", None, "", ""
    )
    lab.work(edit(), LOOK)
    limitation = _kept(lab, "iterative_request_limit")
    assert "Stopped before its end: tests/test_area.py" in limitation


def test_the_input_token_limit_ends_before_it_is_exceeded(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_INPUT_TOKENS", 350)
    lab.work(edit(), LOOK)
    assert "Passed" in _kept(lab, "iterative_input_token_limit")
    assert len(lab.model.requests) == 3  # 100 reported for each


def _usage(monkeypatch, tokens, reported):
    """The server says ``tokens`` for the requests that ``reported`` accepts."""

    from app.tests.test_p52_exec06_iterative_executor import Model

    real = Model.post

    async def post(self, *args, **options):
        response = await real(self, *args, **options)
        body = response.json()
        body["usage"] = {"prompt_tokens": tokens, "completion_tokens": 10}
        if not reported(len(self.requests)):
            del body["usage"]
        response.json = lambda: body
        return response

    monkeypatch.setattr(Model, "post", post)


@pytest.mark.parametrize(
    "reported",
    [lambda n: n == 1, lambda n: n > 1, lambda n: n % 2, lambda n: False],
    ids=["then_never", "not_the_first", "every_second", "never"],
)
def test_a_request_without_reported_usage_counts_by_its_size(
    lab, monkeypatch, reported
):
    # One request of this project is about 5,700 bytes, so about 1,400 tokens.
    _usage(monkeypatch, 1_400, reported)
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_INPUT_TOKENS", 10_000)
    lab.work(edit(), LOOK)
    _kept(lab, "iterative_input_token_limit")
    assert 5 <= len(lab.model.requests) <= 7


def test_the_next_request_is_estimated_with_what_it_adds(lab, monkeypatch):
    commit(lab, **{"shapes/big.py": "".join(f"V{n} = {n}\n" for n in range(900))})
    _usage(monkeypatch, 2_000, lambda _number: True)
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_INPUT_TOKENS", 6_500)
    lab.work(edit(), call("read_file", path="shapes/big.py"))
    # Counted like the last request, a third one would still have been sent.
    _kept(lab, "iterative_input_token_limit")
    assert len(lab.model.requests) == 2


def _later(monkeypatch, seconds):
    later = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    clock = SimpleNamespace(now=lambda _zone: later)
    monkeypatch.setattr(iterative_executor, "datetime", clock)


def test_time_is_kept_for_the_checks_but_not_beyond_the_deadline(lab, monkeypatch):
    lab.work(edit(), LOOK, hooks={2: lambda: _later(monkeypatch, 545)})
    assert "Passed: tests/test_area.py" in _kept(lab, "iterative_time_limit")
    assert len(lab.model.requests) == 2


def test_no_project_code_runs_after_the_deadline(lab, monkeypatch):
    lab.work(edit(), LOOK, hooks={2: lambda: _later(monkeypatch, 601)})
    assert "did not run" in _kept(lab, "iterative_time_limit")
    assert not lab.launcher.requests


def test_a_run_that_waited_for_the_launcher_does_not_start_after_the_deadline(
    lab, monkeypatch
):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    clock = SimpleNamespace(later=0.0)
    asked = []

    def busy(request):
        asked.append(request.timeout_seconds)
        clock.later += 25
        return ExecutionResult(
            request.request_id, "REJECTED", None, "", "", error_code="launcher_busy"
        )

    class Gateway(sandbox_gateway.SandboxExecutionGateway):
        def __init__(self, client):
            super().__init__(client, clock=lambda: time.time() + clock.later)

    lab.launcher.execute = busy
    monkeypatch.setattr(sandbox_gateway, "SandboxExecutionGateway", Gateway)
    monkeypatch.setattr(sandbox_gateway, "_BUSY_POLL_SECONDS", 0)
    lab.work(edit(), LOOK, hooks={2: lambda: setattr(clock, "later", 540)})
    assert "attempt_deadline_reached" in _kept(lab, "iterative_request_limit")
    # About 60, then 35, then 10 seconds are left; each keeps 3 to end the run.
    assert [seconds // 10 for seconds in asked] == [5, 3, 0]


def test_a_stopped_worker_process_ends_its_run(lab):
    cancelled = []
    lab.launcher.cancel = lambda *identity: cancelled.append(identity)

    def terminated(_number):
        for cleanup in list(subprocess_lifecycle._active_cleanup_callbacks):
            cleanup()

    lab.launcher.hook = terminated
    lab.work(edit(), TESTS, DONE)
    assert cancelled == [
        (request.request_id, request.cancellation_token)
        for request in lab.launcher.requests
    ]
    assert not subprocess_lifecycle._active_cleanup_callbacks


def test_a_stop_during_the_final_checks_is_a_stop(lab, monkeypatch):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.launcher.hook = lambda _number: lab.stop()
    lab.work(edit(), LOOK)
    assert lab.outcome["status"] == "rejected"
    ended = latest(lab)
    assert ended.status is TaskStatus.CANCELLED
    assert ended.review.get("outcome") != "incomplete"


def test_a_continuation_without_progress_leaves_the_record_where_it_was(
    lab, monkeypatch
):
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.work(edit(), LOOK)
    _, second = send_back(lab, monkeypatch, LOOK)
    assert lab.outcome["reason"] == "iterative_request_limit"
    assert second.review.get("outcome") != "incomplete"


# ------------------------------------------------------------ model and server


def test_a_model_that_calls_no_tool_is_named_as_the_reason(lab):
    lab.work("I would change the function.")
    ended = latest(lab)
    assert lab.outcome["reason"] == "iterative_tool_calls_unsupported"
    assert "needs a model that calls tools" in ended.error
    assert len(lab.model.requests) == 3
    assert len(lab.deliveries) == 1


def test_arguments_that_arrive_decoded_are_read(lab):
    decoded = edit()
    decoded["function"]["arguments"] = json.loads(decoded["function"]["arguments"])
    lab.work(decoded, DONE)
    assert latest(lab).change["modified"] == ["shapes/area.py"]


def test_reads_cost_no_more_than_asked(lab):
    commit(lab, **{"shapes/big.py": "".join(f"V{n} = {n}\n" for n in range(300))})
    some = call("read_file", path="shapes/big.py", start_line=5, end_line=6)
    whole = call("read_file", path="shapes/big.py")
    lab.work(some, whole, whole, edit("V1 = 7\n", "V1 = 1\n", "shapes/big.py"), whole)
    assert lab.model.seen(2) == "shapes/big.py, lines 5-6 of 300:\nV4 = 4\nV5 = 5\n"
    assert lab.model.seen(3).count("\n") == 301
    assert lab.model.seen(4).startswith("Unchanged. The same output")
    assert "V1 = 7\n" in lab.model.seen(6)


def test_stored_plan_and_guidance_are_advice_not_authority(lab):
    from app.models import LogEntry

    plan = [{"step_number": 1, "description": "Edit the area module first."}]
    with lab.factory() as db:
        db.get(Task, lab.task_id).steps = json.dumps(plan)
        db.add(
            LogEntry(
                session_id=lab.session_id,
                task_id=lab.task_id,
                level="INFO",
                message="[OPERATOR_GUIDANCE] Keep the signature.",
            )
        )
        db.commit()
    lab.work(edit(), TESTS, DONE)
    told = lab.model.requests[0]["messages"][1]["content"]
    assert "- Edit the area module first." in told
    assert "- Keep the signature." in told
    done = latest(lab)
    assert done.status is TaskStatus.DONE, lab.outcome
    assert accept(lab, done.id).status_code == 200


# ------------------------------------------------------------ the record


def _grant(path):
    return PathGrant(
        declare(path), GrantClass.CREATION_AUTHORIZED, GrantProvenance.ACCEPTED_PLAN
    )


def test_grants_conflict_exactly_as_the_rule_for_two_paths_says():
    paths = ["a", "A", "a/b", "a/b/c.py", "a-b", "A/B/d", "ab/c", "a.b", "e/f/g"]
    for left, right in product(paths, repeat=2):
        if paths_conflict(declare(left), declare(right)):
            with pytest.raises(PathGrantError):
                AcceptedPathAuthority._canonical_grants([_grant(left), _grant(right)])
        else:
            AcceptedPathAuthority._canonical_grants([_grant(left), _grant(right)])


def test_the_rule_for_new_files_is_fixed_and_older_records_have_none(tmp_path):
    for name in ("project", "workspace"):
        for path in ("pkg/a.py", ".env", ".github/ci.yml", ".github/x.yml"):
            (tmp_path / name / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name / path).write_text("x = 1\n")
        (tmp_path / name / "link").symlink_to(tmp_path)
    scope = build_task_scope_authority(
        project_id=1,
        task_id=2,
        session_id=3,
        task_execution_id=4,
        description="Change .github/ci.yml, add .github/new.yml. Never touch .env.",
        project_root=tmp_path / "project",
        workspace=tmp_path / "workspace",
    )
    stored = json.loads(json.dumps(scope.to_dict()))
    scope = TaskScopeAuthority.from_dict(stored)
    assert scope.withheld == (".env", ".github/x.yml", "link")

    def kind(path):
        grant = scope.grant_for(declare(path))
        return grant and grant.grant_class.value

    assert kind("pkg/a.py") == kind(".github/ci.yml") == "existing_mutable"
    assert kind("pkg/new/b.toml") == kind(".github/new.yml") == "creation_authorized"
    for path in (".env", ".github/y.yml", "link/x", "PKG/A.py", "pkg", "pkg/a.py/b"):
        assert kind(path) is None, path

    changed = {**stored, "withheld": []}
    with pytest.raises(PathGrantError, match="does not match its identity"):
        TaskScopeAuthority.from_dict(changed)
    older = replace(scope, withheld=None)
    older = TaskScopeAuthority.from_dict(older.to_dict())
    assert older.to_dict()["schema_version"] == "task-scope-authority/1"
    assert older.grant_for(declare("pkg/new.py")) is None
