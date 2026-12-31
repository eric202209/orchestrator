"""P52-EXEC-06: the iterative executor through the real API, Worker and budget.

Two things are scripted: the model server's answers, behind the product's own
HTTP client, and the Launcher, which runs the Gateway's real request with this
Python instead of a container. Nothing here shows how well a model codes or how
well the Launcher contains.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Settings, settings
from app.database import Base
from app.db_migrations import run_schema_migrations
from app.models import (
    LogEntry,
    Project,
    ProviderRequestReservation,
    Session as SessionModel,
    Task,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
    WorkflowBudget,
)
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.providers import openai_chat_adapter
from app.services.execution import workflow_budget
from app.services.orchestration.execution import iterative_executor
from app.services.sandbox_bridge.contract import ExecutionResult, decode_tool_invocation
from app.services.tasks.service import TaskService
from app.tasks import worker
from app.tests.test_p46d04_canonical_lifecycle_reliability import (
    _accept,
    _assert_stopped,
    _launcher,
    world,  # noqa: F401  the original project and its scripted Plan
)
from app.tests.test_phase40e4r3b1r3_durable_dispatch import (
    MIGRATION_059,
    MIGRATION_060,
)

TEXT = "Areas are exact\n\n`area` returns width * height without rounding."
OLD, GOOD = "round(width * height)", "width * height"
AREA = "def area(width, height):\n    return round(width * height)\n"
FILES = {
    "shapes/__init__.py": "",
    "shapes/area.py": AREA,
    "tests/test_area.py": (
        "from shapes.area import area\n\n\n"
        "def test_area():\n    assert area(2, 3) == 6\n"
    ),
    ".env": "TOKEN=hidden-value\n",
    ".github/ci.yml": "on: main\n",
}


@pytest.fixture
def db_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'exec06.sqlite3'}",
        connect_args={"check_same_thread": False, "timeout": 2},
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    run_schema_migrations(engine, (MIGRATION_059, MIGRATION_060))
    try:
        yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    finally:
        engine.dispose()


def call(name, **arguments):
    return {
        "id": f"c-{name}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def edit(new=GOOD, old=OLD, path="shapes/area.py"):
    return call("edit_file", path=path, old=old, new=new)


TESTS = call("run_tests", paths=["tests/test_area.py"])
DONE = call("finish", summary="area is exact")


class Model:
    """A chat server: one scripted answer per request, the last one repeats."""

    def __init__(self, *answers):
        self.answers, self.requests, self.hooks = answers, [], {}

    def client(self, **_options):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        return False

    async def post(self, _url, headers=None, json=None):
        self.requests.append(globals()["json"].loads(globals()["json"].dumps(json)))
        number = len(self.requests)
        waits = self.hooks.get(number, lambda: None)()
        if asyncio.iscoroutine(waits):
            await waits
        answer = self.answers[min(number, len(self.answers)) - 1]
        message = {"role": "assistant", "content": None}
        if isinstance(answer, str):
            message["content"] = answer
        else:
            message["tool_calls"] = answer if isinstance(answer, list) else [answer]
        body = {
            "model": json["model"],
            "choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }
        return SimpleNamespace(
            status_code=200,
            headers={},
            content=b"{}",
            json=lambda: body,
            raise_for_status=lambda: None,
        )

    def seen(self, number):
        """The last tool output that request ``number`` carried."""

        return self.requests[number - 1]["messages"][-1]["content"]


def _really_run(client, tmp_path):
    def execute(request):
        client.requests.append(request)
        if client.hook:
            client.hook(len(client.requests))
        tool, args = decode_tool_invocation(request.code)
        folder = tmp_path / f"run-{len(client.requests)}"
        for entry in request.workspace_snapshot:
            target = folder / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(entry["content"]))
        done = subprocess.run(
            [sys.executable, "-m", tool, *args],
            cwd=folder,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        )
        status = "SUCCESS" if done.returncode == 0 else "EXECUTION_FAILED"
        return ExecutionResult(
            request.request_id, status, done.returncode, done.stdout, done.stderr
        )

    client.execute = execute
    return client


@pytest.fixture
def lab(world, monkeypatch, tmp_path):  # noqa: F811
    """The P46D-04 world with a package, the real runtime and enforced limits."""

    for name, text in FILES.items():
        (world.workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (world.workspace / name).write_text(text)
    git = ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
    for arguments in (["add", "-A", "-f"], ["commit", "-qm", "package"]):
        subprocess.run([*git, *arguments], cwd=world.workspace, check=True)
    with world.factory() as db:
        task = db.get(Task, world.task_id)
        task.title, task.description = TEXT.splitlines()[0], TEXT
        task.coding_workflow = "iterative"
        db.commit()
    for name, value in (
        ("WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True),
        ("WORKFLOW_BUDGET_POLICY_ID", "normal"),
        ("WORKFLOW_BUDGET_POLICY_VERSION", "1"),
        ("WORKFLOW_BUDGET_MAX_REQUESTS", 6),
        ("WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600),
        ("OPENAI_CHAT_COMPLETIONS_BASE_URL", "http://model.invalid/v1"),
    ):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(worker, "create_agent_runtime", REAL_RUNTIME)
    world.launcher = _really_run(_launcher(monkeypatch), tmp_path)

    def work(*answers, hooks=None):
        world.model = Model(*answers)
        world.model.hooks = hooks or {}
        monkeypatch.setattr(
            openai_chat_adapter.httpx, "AsyncClient", world.model.client
        )
        world.run()
        return world.state()

    world.work = work
    return world


REAL_RUNTIME = worker.create_agent_runtime


def _source(lab):
    return (lab.workspace / "shapes/area.py").read_text()


def _change(lab):
    with lab.factory() as db:
        record = db.query(TaskExecutionChangeSet).one_or_none()
        if record is None:
            return []
        return sorted(
            [*record.added_files, *record.modified_files, *record.deleted_files]
        )


def _failed(lab, state, reason):
    assert (state["task"], state["execution"]) == (TaskStatus.FAILED,) * 2
    assert lab.outcome["reason"] == reason
    assert _accept(lab).status_code == 409
    assert _source(lab) == AREA
    assert len(lab.deliveries) == 1  # one attempt, no automatic retry


def test_read_edit_check_finish_is_held_and_published_only_after_approval(lab):
    state = lab.work(
        call("search", pattern="round", path="."),
        call("read_file", path="shapes/area.py"),
        edit(),
        TESTS,
        DONE,
    )
    assert (state["task"], state["execution"]) == (TaskStatus.DONE, TaskStatus.DONE)
    assert state["review"]["held_for_review"] is True
    assert _change(lab) == ["shapes/area.py"]
    model = lab.model
    assert "shapes/area.py:2:" in model.seen(2)
    assert model.seen(3) == "shapes/area.py, lines 1-2 of 2:\n" + AREA
    assert model.seen(5).startswith("PASSED") and "1 passed" in model.seen(5)
    first = model.requests[0]
    assert TEXT in first["messages"][1]["content"]
    assert {t["function"]["name"] for t in first["tools"]} == {
        *("list_files", "read_file", "search", "edit_file", "run_tests"),
        *("create_file", "delete_file", "run_temporary_test", "finish"),
    }

    with lab.factory() as db:
        task = db.get(Task, lab.task_id)
        attempt = db.query(TaskExecution).one()
        budget = db.query(WorkflowBudget).one()
        assert task.steps is None
        scopes = db.query(TaskCheckpoint).filter_by(
            checkpoint_type="task_scope_authority"
        )
        scope = json.loads(scopes.one().state_snapshot)
        assert scope["task_execution_id"] == attempt.id
        # Counted by the existing owner, under the experiment's own limits.
        assert (budget.max_requests, budget.max_duration_seconds) == (16, 600)
        assert (budget.reserved_requests, budget.status) == (5, "CLOSED")
        assert (attempt.tokens_in, attempt.tokens_out) == (500, 50)
        rows = db.query(ProviderRequestReservation)
        assert {row.stage for row in rows} == {"iterative_execution"}

    assert _source(lab) == AREA
    assert _accept(lab).status_code == 200
    assert _source(lab) == AREA.replace(OLD, GOOD)


def test_failed_action_and_failed_test_are_observed_and_corrected(lab):
    state = lab.work(
        edit(old="round( width*height )"),
        edit(new="width + height"),
        TESTS,
        edit(old="width + height"),
        TESTS,
        DONE,
    )
    assert "old occurs 0 times" in lab.model.seen(2)
    assert lab.model.seen(4).startswith("FAILED (exit code 1)")
    assert "assert 5 == 6" in lab.model.seen(4)
    assert lab.model.seen(6).startswith("PASSED")
    assert state["review"]["held_for_review"] is True


def _verification(lab):
    with lab.factory() as db:
        rows = db.query(TaskCheckpoint).filter_by(
            checkpoint_type="validation_task_completion"
        )
        details = json.loads(rows.all()[-1].state_snapshot)["details"]
    return details["validation_evidence"]["task_behavior_verification"]["status"]


def test_breaking_an_original_test_is_no_candidate(lab):
    state = lab.work(edit(new="width + height"), TESTS, DONE)
    assert state["execution"] is TaskStatus.FAILED
    assert _accept(lab).status_code == 409
    assert _source(lab) == AREA


def _older_failures(lab):
    with lab.factory() as db:
        review = db.query(TaskExecutionChangeSet).one().review_decision
    return review["task_behavior_verification"]["failures_before_task"]["tests"]


def test_failure_older_than_the_task_is_named_as_older_and_held(lab):
    older = call("run_tests", paths=["test_calculator.py"])
    state = lab.work(edit(), older, DONE)
    assert lab.model.seen(3).startswith("FAILED")
    assert state["review"]["held_for_review"] is True
    assert state["review"]["verification_insufficient"]
    assert _verification(lab) != "verification_failed"
    assert _older_failures(lab) == ["test_calculator.py::test_value"]


def temporary(*lines):
    code = "from shapes.area import area\n\n\n" + "\n".join(lines) + "\n"
    return call("run_temporary_test", code=code)


EXACT = temporary("def test_exact():", "    assert area(0.5, 0.5) == 0.25")
STAGE = "iterative_temporary_test"


def _records(lab):
    root = Path(os.environ["RUNTIME_ROOT"])
    lines = [
        json.loads(line)
        for path in root.rglob("*verification*.jsonl")
        for line in path.read_text().splitlines()
    ]
    assert lines
    return lines


def _workspace_files(lab):
    with lab.factory() as db:
        attempt = db.query(TaskExecution).one().id
    root = next(iter(Path(os.environ["RUNTIME_ROOT"]).glob(f"tasks/*/{attempt}")))
    return {path.name for path in root.rglob("*")}


def test_temporary_test_reproduces_and_confirms_but_leaves_nothing(lab, monkeypatch):
    copies, seen = [], []
    real = iterative_executor.run_contained_tool

    def spy(context, tool, args, place, *rest, **options):
        copies.append((context.verification_stage, Path(place)))
        seen.append(_workspace_files(lab))
        return real(context, tool, args, place, *rest, **options)

    monkeypatch.setattr(iterative_executor, "run_contained_tool", spy)
    state = lab.work(EXACT, edit(), EXACT, TESTS, DONE)
    model = lab.model
    assert model.seen(2).startswith("Temporary test: FAILED (exit code 1)")
    assert "assert 0 == 0.25" in model.seen(2)
    assert model.seen(4).startswith("Temporary test: PASSED")
    assert model.seen(5).startswith("PASSED")

    # It ran on a copy with the current changes, which is gone; the workspace
    # never held it, not even during the run.
    assert [stage for stage, _ in copies] == [STAGE, STAGE, "iterative_execution"]
    for stage, place in copies[:2]:
        assert not place.exists()
    assert not any("test_temporary_check.py" in names for names in seen)
    sent = [
        {entry["path"] for entry in request.workspace_snapshot}
        for request in lab.launcher.requests
    ]
    assert [("test_temporary_check.py" in paths) for paths in sent[:3]] == [
        *(True, True, False)
    ]
    # Completion's own runs do not have it either.
    assert not any("test_temporary_check.py" in paths for paths in sent[2:])

    # Not in the change, nor in what the reviewer publishes.
    assert state["review"]["held_for_review"] is True
    assert _change(lab) == ["shapes/area.py"]
    assert _accept(lab).status_code == 200
    assert not list(lab.workspace.rglob("test_temporary_check.py"))
    assert (lab.workspace / "tests/test_area.py").read_text() == FILES[
        "tests/test_area.py"
    ]
    # Its records say what they are.
    marked = [r for r in _records(lab) if r["verification_stage"] == STAGE]
    assert [r["process_exit_code"] for r in marked] == [1, 0]


def test_passing_temporary_test_proves_nothing_about_the_candidate(lab):
    trivial = temporary("def test_always():", "    assert True")
    state = lab.work(edit(new="width + height"), trivial, DONE)
    assert lab.model.seen(3).startswith("Temporary test: PASSED")
    # Completion's own run finds the broken original test.
    assert state["execution"] is TaskStatus.FAILED
    assert _accept(lab).status_code == 409


def test_temporary_test_does_not_replace_a_failed_check(lab):
    older = call("run_tests", paths=["test_calculator.py"])
    state = lab.work(edit(), older, EXACT, DONE)
    assert lab.model.seen(4).startswith("Temporary test: PASSED")
    assert state["review"]["verification_insufficient"]
    assert _verification(lab) != "verification_failed"
    assert _older_failures(lab) == ["test_calculator.py::test_value"]


def test_failing_temporary_test_is_no_finding_about_the_candidate(lab):
    wrong = temporary("def test_wrong():", "    assert area(2, 3) == 7")
    state = lab.work(edit(), wrong, DONE)
    assert lab.model.seen(3).startswith("Temporary test: FAILED")
    assert state["review"]["held_for_review"] is True
    assert _verification(lab) == "existing_tests_only"


def test_what_a_temporary_test_writes_stays_in_the_sandbox(lab):
    writes = temporary(
        "def test_writes():",
        "    from pathlib import Path",
        "    for name in ('shapes/area.py', 'tests/test_area.py', 'new.py'):",
        "        Path(name).write_text('changed = 1')",
        "    print('observed', area(2, 3))",
    )
    lab.work(writes, edit(), DONE)
    assert "observed 6" in lab.model.seen(2)
    assert _change(lab) == ["shapes/area.py"]
    assert _accept(lab).status_code == 200
    assert _source(lab) == AREA.replace(OLD, GOOD)


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("def test_x(:\n", "Temporary test: FAILED (exit code 2)"),
        ("VALUE = 1\n", "Temporary test: No test ran"),
    ],
)
def test_temporary_test_that_shows_nothing_says_so(lab, code, said):
    lab.work(call("run_temporary_test", code=code), edit(), DONE)
    assert lab.model.seen(2).startswith(said)


def test_temporary_test_without_launcher_did_not_run(lab):
    def down(_request):
        raise OSError("launcher down")

    lab.launcher.execute = down
    lab.work(EXACT, edit(), DONE)
    assert lab.model.seen(2).startswith("Not done: the tests did not run")


def test_stop_during_a_temporary_test_discards_its_result(lab):
    lab.launcher.hook = lambda _number: lab.stop()
    state = lab.work([EXACT, edit()], DONE)
    assert lab.outcome["reason"].startswith("late_result:")
    _assert_stopped(state)
    assert len(lab.model.requests) == 1
    assert not _change(lab)


def test_checks_before_the_last_edit_do_not_count(lab):
    older = call("run_tests", paths=["test_calculator.py"])
    lab.work(older, edit(), DONE)
    assert _verification(lab) == "existing_tests_only"  # Completion's own run


def test_unavailable_checks_are_said_to_be_unavailable(lab):
    def down(_request):
        raise OSError("launcher down")

    lab.launcher.execute = down
    state = lab.work(edit(), TESTS, DONE)
    assert "the tests did not run" in lab.model.seen(3)
    assert not state["review"].get("publication_eligible")
    assert _source(lab) == AREA


def test_file_keeps_its_windows_line_endings(lab):
    path = lab.workspace / "shapes/area.py"
    path.write_bytes(AREA.replace("\n", "\r\n").encode())
    git = ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
    subprocess.run([*git, "commit", "-qam", "crlf"], cwd=lab.workspace, check=True)
    several = edit(AREA.replace(OLD, GOOD), AREA)
    lab.work(several, DONE)
    assert _accept(lab).status_code == 200
    changed = AREA.replace(OLD, GOOD).replace("\n", "\r\n").encode()
    assert path.read_bytes() == changed


@pytest.mark.parametrize(
    ("action", "refusal"),
    [
        (edit("shown", "hidden", ".env"), "credentials"),
        (edit("push", "main", ".github/ci.yml"), "no existing_mutable grant"),
        (call("create_file", path=".env.local", content=""), "no creation_auth"),
        (call("create_file", path=".github/b.yml", content=""), "no creation_auth"),
        (call("create_file", path="deploy.key", content=""), "no creation_auth"),
        (call("create_file", path="Shapes/Area.py", content=""), "no creation_auth"),
        (call("create_file", path="shapes/area.py/x", content=""), "path_"),
        (call("create_file", path="shapes/area.py", content=""), "path exists"),
        (call("create_file", path="../outside.py", content=""), "path_"),
        (call("create_file", path="/tmp/outside.py", content=""), "path_"),
        (call("create_file", path=".git/hooks/x", content=""), "path_"),
        (call("create_file", path="venv/x.py", content=""), "no creation_auth"),
        (call("create_file", path="a.py", content="\ud800"), "unicodeencodeerror"),
        (call("delete_file", path="calculator.py"), "not deletion_authorized"),
        (call("delete_file", path="shapes"), "discovery_path"),
        (call("delete_file", path="../outside.py"), "discovery_path"),
        (edit("a", "b", "shapes/new.py"), "discovery_path_missing"),
        (edit("a", "b", "../outside.py"), "discovery_path_observation_failed"),
        (edit("a", "b", "/etc/passwd"), "discovery_path_observation_failed"),
        (edit("a", "b", ".git/config"), "discovery_path"),
        (call("read_file", path="../outside.py"), "discovery_path"),
        (call("read_file", path=".env"), "credentials"),
        (call("list_files", path=".."), "discovery_path_unsafe"),
        (call("search", pattern="x", path="/etc"), "discovery_path_unsafe"),
        (call("run_tests", paths=["-p", "evil"]), "without options"),
        (call("run_tests", paths=["../x.py"]), "cannot be selected"),
        (call("run_tests", paths=["a.py; id"]), "without options"),
        (call("run_tests", paths=["a.py;id"]), "cannot be selected"),
        (call("shell", command="id"), "there is no tool 'shell'"),
        (call("read_file", path=7), "wrong type"),
        (call("read_file"), "missing arguments: path"),
    ],
)
def test_action_outside_the_authority_does_not_happen(lab, action, refusal):
    state = lab.work(action, edit(), DONE)
    assert lab.model.seen(2).startswith("Not done: ")
    assert refusal in lab.model.seen(2).lower()
    assert "hidden-value" not in json.dumps(lab.model.requests)
    assert _change(lab) == ["shapes/area.py"]  # only the permitted edit
    assert state["review"]["held_for_review"] is True


@pytest.mark.parametrize("folder", [False, True])
@pytest.mark.parametrize(
    "name", ["edit_file", "read_file", "run_tests", "run_temporary_test"]
)
def test_replaced_link_is_refused_by_name_and_ends_the_attempt(
    lab, monkeypatch, tmp_path, folder, name
):
    """Actions cannot create a link; here something else replaced the path."""

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "area.py").write_text("SECRET = 'outside' # round(width * height)\n")

    def replace():
        with lab.factory() as db:
            attempt = db.query(TaskExecution).one().id
        root = next(iter(Path(os.environ["RUNTIME_ROOT"]).glob(f"tasks/*/{attempt}")))
        path = root / ("shapes" if folder else "shapes/area.py")
        if folder:
            path.rename(root / "moved")
            path.symlink_to(outside)
        else:
            path.unlink()
            path.symlink_to(outside / "area.py")

    action = {
        "edit_file": edit(),
        "read_file": call("read_file", path="shapes/area.py"),
        "run_tests": TESTS,
        "run_temporary_test": EXACT,
    }[name]
    state = lab.work(action, DONE, hooks={1: replace})
    assert lab.model.seen(2).startswith("Not done: ")
    assert "symlink" in lab.model.seen(2)
    assert "SECRET" not in json.dumps(lab.model.requests)
    assert (outside / "area.py").read_text().endswith("round(width * height)\n")
    _failed(lab, state, "iterative_workspace_unsafe")


def test_no_effective_change_ends_the_attempt(lab):
    state = lab.work(edit(), edit(OLD, GOOD), DONE)
    _failed(lab, state, "iterative_no_effective_change")


def test_request_limit_ends_the_attempt_without_a_candidate(lab):
    state = lab.work(edit(), call("list_files", path="."))
    _failed(lab, state, "iterative_request_limit")
    assert len(lab.model.requests) == 16


def test_time_limit_is_kept_before_requests_and_actions(lab, monkeypatch):
    def late():
        later = datetime.now(timezone.utc) + timedelta(seconds=601)
        monkeypatch.setattr(
            iterative_executor,
            "datetime",
            SimpleNamespace(now=lambda _zone: later),
        )

    state = lab.work(edit(), edit("0", GOOD), hooks={2: late})
    _failed(lab, state, "iterative_time_limit")
    assert _change(lab) == ["shapes/area.py"]  # the second edit did not happen
    assert len(lab.model.requests) == 2


def test_budget_owner_refuses_a_request_after_the_deadline(lab, monkeypatch):
    now = workflow_budget._trusted_utc_now

    def late():
        monkeypatch.setattr(
            workflow_budget, "_trusted_utc_now", lambda: now() + timedelta(seconds=601)
        )

    state = lab.work(call("list_files", path="."), hooks={1: late})
    _failed(lab, state, "iterative_time_limit")
    assert len(lab.model.requests) == 1


def test_running_request_is_cut_off_at_the_time_limit(lab, monkeypatch):
    now, later = workflow_budget._trusted_utc_now, timedelta(seconds=535)

    def nearly_over():
        monkeypatch.setattr(workflow_budget, "_trusted_utc_now", lambda: now() + later)
        clock = SimpleNamespace(now=lambda zone: datetime.now(zone) + later)
        monkeypatch.setattr(iterative_executor, "datetime", clock)

    started = []

    def blocked():
        started.append(time.monotonic())
        return asyncio.sleep(30)

    read = call("list_files", path=".")
    state = lab.work(read, hooks={1: nearly_over, 2: blocked})
    assert time.monotonic() - started[0] < 15
    _failed(lab, state, "iterative_time_limit")
    assert len(lab.model.requests) == 2


@pytest.mark.parametrize("force", [False, True])
def test_stop_during_a_request_discards_its_answer(lab, force):
    """The Worker is not killed here, as a live Stop would; it must still end."""

    state = lab.work(edit(), DONE, hooks={1: lambda: lab.stop(force=force)})
    assert lab.outcome["status"] == "rejected"
    _assert_stopped(state)
    assert len(lab.model.requests) == 1
    assert not _change(lab)
    assert _accept(lab).status_code == 409


def test_stop_between_actions_and_during_a_test_run(lab):
    lab.launcher.hook = lambda _number: lab.stop()
    state = lab.work([edit(), TESTS, edit("0", GOOD)], DONE)
    assert lab.outcome["status"] == "rejected"
    assert lab.outcome["reason"].startswith("late_result:")
    _assert_stopped(state)
    assert len(lab.model.requests) == 1
    assert _accept(lab).status_code == 409


def test_attempt_of_an_older_session_generation_ends(lab):
    def newer_generation():
        with lab.factory() as db:
            db.get(SessionModel, lab.session_id).instance_id = "9" * 32
            db.commit()

    lab.work(edit(), DONE, hooks={1: newer_generation})
    assert lab.outcome["status"] == "rejected"
    assert "session_generation_mismatch" in lab.outcome["reason"]
    assert not _change(lab)


def test_publisher_refuses_without_the_matching_approval(lab):
    lab.work(edit(), TESTS, DONE)
    with lab.factory() as db:
        task = db.get(Task, lab.task_id)
        service = TaskService(db)
        attempt = db.query(TaskExecution).one().id
        change = service.get_task_execution_change_set(task_execution_id=attempt)
        for approval, reason in (
            (None, "publication_approval_required"),
            (
                {
                    "approved_by": "o",
                    "task_execution_id": attempt + 1,
                    "candidate_delta_identity": "0" * 64,
                },
                "publication_approval_mismatch",
            ),
        ):
            with pytest.raises(Exception, match=reason):
                service.promote_change_set_into_baseline(
                    db.get(Project, lab.project_id), task, change, approval=approval
                )
    assert _source(lab) == AREA


def test_answers_without_a_usable_call_are_explained(lab):
    broken = {"id": "x", "type": "function"}
    broken["function"] = {"name": "edit_file", "arguments": '{"path": "shapes'}
    state = lab.work("I will fix it.", broken, edit(), DONE)
    assert "Answer with a tool call" in lab.model.seen(2)
    assert "not valid JSON" in lab.model.seen(3)
    sent_back = lab.model.requests[2]["messages"][-2]["tool_calls"][0]
    assert sent_back["function"]["arguments"] == "{}"
    assert state["review"]["held_for_review"] is True


def test_oldest_output_is_dropped_to_keep_the_request_within_its_limit(lab):
    big = "\n".join(f"VALUE_{n} = {n:0>60}" for n in range(3000))
    (lab.workspace / "shapes/big.py").write_text(big)
    git = ["git", "-c", "user.email=p@example.invalid", "-c", "user.name=p"]
    for arguments in (["add", "-A"], ["commit", "-qm", "big"]):
        subprocess.run([*git, *arguments], cwd=lab.workspace, check=True)
    reads = [
        call("read_file", path="shapes/big.py", start_line=n * 100 + 1)
        for n in range(10)
    ]
    state = lab.work(*reads, edit(), DONE)
    sizes = [len(json.dumps(request)) for request in lab.model.requests]
    assert 32_768 < max(sizes) <= 65_536
    last = lab.model.requests[-1]["messages"]
    assert last[1]["content"].startswith("Task:\n" + TEXT)
    assert last[3]["content"] == iterative_executor._REMOVED
    assert last[-1]["content"].startswith("Changed shapes/area.py")
    assert state["review"]["held_for_review"] is True


def choose(lab, workflow):
    with lab.factory() as db:
        db.get(Task, lab.task_id).coding_workflow = workflow
        db.commit()


@pytest.mark.parametrize("workflow", [None, "plan"])
def test_other_task_keeps_planning_and_the_normal_limits(lab, monkeypatch, workflow):
    choose(lab, workflow)
    monkeypatch.setattr(
        iterative_executor,
        "execute_iterative_attempt",
        lambda **_: pytest.fail("not selected"),
    )
    try:
        lab.work("no plan")
    except Exception:  # how Planning fails on this answer is not the subject
        pass
    with lab.factory() as db:
        budget = db.query(WorkflowBudget).one()
        assert (budget.policy_id, budget.max_requests) == ("normal", 6)
        stages = {row.stage for row in db.query(ProviderRequestReservation)}
        assert stages and "iterative_execution" not in stages
    assert all("tools" not in request for request in lab.model.requests)


def test_a_running_attempt_keeps_the_workflow_it_was_started_with(lab):
    state = lab.work(edit(), DONE, hooks={1: lambda: choose(lab, "plan")})
    assert state["task"] is TaskStatus.DONE
    assert len(lab.model.requests) == 2


def test_unsupported_attempts_are_refused_by_name(lab, monkeypatch):
    lab.provider.backend_descriptor = get_backend_descriptor("direct_ollama")
    monkeypatch.setattr(worker, "create_agent_runtime", lambda *a, **k: lab.provider)
    state = lab.work(DONE)
    _failed(lab, state, "iterative_backend_unsupported")
    assert not lab.model.requests
    with lab.factory() as db:
        assert db.query(LogEntry).count()
