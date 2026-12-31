"""P52-PRODUCT-21: older failures, test maintenance and the chosen workflow."""

# flake8: noqa: F811
from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, text

from app.config import settings
from app.db_migrations import (
    _migration_062_task_coding_workflow,
    _verify_062_task_coding_workflow,
)
from app.models import (
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
    WorkflowBudget,
)
from app.services.execution.coding_workflow import (
    ITERATIVE,
    ITERATIVE_POLICY_ID,
    PLAN,
    attempt_workflow,
    new_attempt_workflow,
    task_workflow,
    unsupported_reason,
)
from app.services.execution.workflow_lifecycle import dispatch_value_sha256
from app.services.orchestration.execution import baseline_comparison as bc
from app.tests.contained_outcomes import run_with_outcomes
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    AREA,
    DONE,
    call,
    choose,
    db_session_factory,
    edit,
    lab,
    world,
)
from app.tests.test_p52_exec17_iterative_capabilities import (
    FIXED,
    accept,
    commit,
    create,
    describe,
    latest,
    send_back,
)

TEST = "tests/test_area.py"
OLD_FAILURE = (
    "\n\ndef test_command():\n"
    "    import subprocess\n\n"
    '    subprocess.run(["no-such-project-command"], check=True)\n'
)
OLDER = "tests/test_old.py::test_command"
ALL = call("run_tests", paths=["tests"])


@pytest.fixture(autouse=True)
def fresh_cache():
    bc._CACHE.clear()


def behavior(done):
    return done.review["task_behavior_verification"]


# --- Whose failure it is ------------------------------------------------------


def test_older_failures_of_the_whole_folder_are_named_as_older(lab):
    """EVAL-19, Task 527: held as a failed check, without a word on whose."""

    missing = "def test_data(data_regression):\n    data_regression.check({})\n"
    commit(lab, **{"tests/test_old.py": OLD_FAILURE, "tests/test_data.py": missing})
    lab.work(edit(), ALL, DONE)
    done = latest(lab)
    assert done.status is TaskStatus.DONE, done.error
    assert behavior(done)["status"] != "verification_failed"
    older = behavior(done)["failures_before_task"]
    assert older["count"] == 2 and OLDER in older["tests"]
    assert older["missing"] == ["fixture data_regression"]
    assert "new_failures" not in behavior(done)
    # Naming them is no evidence for the change.
    assert done.review["verification_insufficient"] is True
    assert not done.review["publication_eligible"]


def test_a_new_regression_beside_older_failures_is_named_as_new(lab):
    works = "from shapes.area import area\n\n\ndef test_sum():\n    assert area(3, 4) == 12\n"
    commit(lab, **{"tests/test_old.py": OLD_FAILURE, "tests/test_sum.py": works})
    lab.work(edit("round(width * height) + (width == 3)"), ALL, DONE)
    done = latest(lab)
    recorded = behavior(done) if done.review else {}
    said = f"{done.error} {json.dumps(recorded)}"
    assert "1 new failure(s)" in said and "tests/test_sum.py::test_sum" in said
    assert recorded["status"] == "verification_failed"
    assert recorded["new_failures"] == ["tests/test_sum.py::test_sum"]
    assert done.review["held_for_review"] and not done.review["publication_eligible"]


@pytest.mark.parametrize("new", [False, True])
def test_an_exhausted_change_says_whose_failures_are_left(lab, monkeypatch, new):
    """EVAL-19, Task 531: the same words for an older failure and a new one."""

    commit(lab, **{"tests/test_old.py": OLD_FAILURE})
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.work(edit("width + height" if new else "height * width"), ALL)
    ended = latest(lab)
    assert ended.status is TaskStatus.FAILED
    left = behavior(ended)
    assert left["status"] == "attempt_incomplete"
    assert left["failures_before_task"]["tests"] == [OLDER]
    assert ("new failure(s)" in left["limitation"]) is new
    assert left.get("new_failures") == ([f"{TEST}::test_area"] if new else None)
    assert not ended.review["publication_eligible"]
    assert accept(lab, ended.id).status_code == 409


def test_a_comparison_that_was_refused_is_no_result(lab, monkeypatch):
    from app.services.orchestration.execution import iterative_executor

    commit(lab, **{"tests/test_old.py": OLD_FAILURE})
    monkeypatch.setattr(
        iterative_executor, "compare_with_original_project", lambda *a, **k: None
    )
    lab.work(edit(), ALL, DONE)
    done = latest(lab)
    assert behavior(done)["status"] == "verification_failed"
    assert "is not known" in behavior(done)["limitation"]


def test_the_report_names_a_missing_fixture_and_an_import_error(tmp_path):
    (tmp_path / "test_a.py").write_text("def test_a(no_such):\n    pass\n")
    (tmp_path / "test_b.py").write_text("import no_such_module\n")
    _code, output = run_with_outcomes(
        tmp_path, ["test_a.py", "test_b.py", "--continue-on-collection-errors"]
    )
    kinds = {
        test: error
        for test, found in bc.parse_report(output).failures.items()
        for _outcome, error in found
    }
    assert kinds["test_a.py::test_a"] == "fixture 'no_such' not found"
    assert "ModuleNotFoundError" in kinds["test_b.py"]


# --- Test maintenance ---------------------------------------------------------

BODY = "    assert area(2, 3) == 6\n"
HEAD = "from shapes.area import area\n\n\n"
RENAMED = {TEST: f"{HEAD}def test_area_of_a_rectangle():\n{BODY}"}
TABLE = {
    TEST: "import pytest\n\nfrom shapes.area import area\n\n\n"
    '@pytest.mark.parametrize("w, h, a", [(2, 3, 6), (1, 1, 1)])\n'
    "def test_values(w, h, a):\n    assert area(w, h) == a\n"
}
HELPER = {
    TEST: f"{HEAD}def check(w, h, a):\n    assert area(w, h) == a\n\n\n"
    "def test_area():\n    check(2, 3, 6)\n"
}
MOVED = {
    TEST: f"{HEAD}def test_other():\n    assert area(1, 1) == 1\n",
    "tests/test_moved.py": f"{HEAD}def test_area():\n{BODY}",
}


def rewrite(lab, files):
    actions = []
    for path, content in files.items():
        target = lab.workspace / path
        actions.append(
            edit(content, target.read_text(), path)
            if target.exists()
            else create(path, content)
        )
    return actions


@pytest.mark.parametrize("files", [RENAMED, TABLE, HELPER, MOVED])
@pytest.mark.parametrize("older", [False, True])
def test_maintained_tests_are_reviewed_with_their_original_result(lab, files, older):
    assert (lab.workspace / TEST).read_text() == f"{HEAD}def test_area():\n{BODY}"
    if older:
        commit(lab, **{"tests/test_old.py": OLD_FAILURE})
    lab.work(edit(), rewrite(lab, files), ALL, DONE)
    done = latest(lab)
    assert done.status is TaskStatus.DONE, done.error
    seen = behavior(done)
    assert seen["changed_original_tests"] == [f"{TEST}::test_area"]
    assert seen["original_test_versions"]["status"] == "pass"
    assert "new_failures" not in seen and seen["status"] != "verification_failed"
    assert done.review["held_for_review"] and not done.review["publication_eligible"]
    assert accept(lab, done.id).status_code == 200


@pytest.mark.parametrize(
    "files",
    [
        {TEST: f"{HEAD}def test_other():\n    assert area(1, 1) == 2\n"},
        {TEST: f"{HEAD}def test_area():\n    assert area(2, 3) in (5, 6)\n"},
    ],
)
def test_a_change_only_its_own_tests_accept_is_a_named_conflict(lab, files):
    lab.work(edit("width + height"), rewrite(lab, files), DONE)
    done = latest(lab)
    conflict = behavior(done)["original_test_versions"]
    assert conflict["status"] == "conflict"
    assert conflict["tests"] == [f"{TEST}::test_area"]
    assert done.review["held_for_review"] and not done.review["publication_eligible"]


def test_a_declared_removal_of_a_test_file_shows_its_original_result(lab):
    describe(lab, f"Return the exact area.\n\nDelete: {TEST}\n")
    moved = create("tests/test_moved.py", f"{HEAD}def test_area():\n{BODY}")
    lab.work(edit("width + height"), moved, call("delete_file", path=TEST), DONE)
    done = latest(lab)
    said = f"{done.error} {json.dumps(done.review)}"
    assert "conflict" in said or done.status is TaskStatus.FAILED
    assert accept(lab, done.id).status_code == 409


# --- The chosen workflow ------------------------------------------------------


def url(lab, tail=""):
    return f"/api/v1/tasks/{lab.task_id}{tail}"


def test_the_choice_is_made_with_the_task_and_kept(lab):
    with lab.factory() as db:
        project = db.get(Task, lab.task_id).project_id
    body = {"project_id": project, "title": "A", "coding_workflow": "iterative"}
    made = lab.client.post("/api/v1/tasks", json=body)
    assert made.status_code == 201, made.text
    assert made.json()["coding_workflow"] == "iterative"
    plain = lab.client.post("/api/v1/tasks", json={"project_id": project, "title": "B"})
    shown = lab.client.get(f"/api/v1/tasks/{plain.json()['id']}").json()
    assert shown["coding_workflow"] == "plan"
    body["coding_workflow"] = "other"
    assert lab.client.post("/api/v1/tasks", json=body).status_code == 422


@pytest.mark.parametrize(
    ("setting", "value", "help_text"),
    [
        ("EXECUTION_BACKEND", "direct_ollama", "/v1 address"),
        ("EXECUTION_BACKEND", "openai_responses_api", "vLLM"),
        ("EXECUTION_BACKEND", "local_openclaw", "vLLM"),
        (
            "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED",
            False,
            "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED=true",
        ),
    ],
)
def test_an_installation_that_cannot_run_it_says_what_to_change(
    lab, monkeypatch, setting, value, help_text
):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "openai_chat_completions")
    choose(lab, "plan")
    monkeypatch.setattr(settings, setting, value)
    refused = lab.client.put(url(lab), json={"coding_workflow": "iterative"})
    assert refused.status_code == 409 and help_text in refused.json()["detail"]
    # Chosen before the configuration changed: refused, not run another way.
    choose(lab, "iterative")
    started = lab.client.post(url(lab, "/retry"), json={"session_id": lab.session_id})
    assert started.status_code == 409 and help_text in started.json()["detail"]
    with lab.factory() as db:
        assert db.query(TaskExecution).count() == 0
        assert unsupported_reason(db, PLAN, execution_profile="review_only") is None


def test_the_choice_cannot_change_under_an_active_attempt(lab, monkeypatch):
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "openai_chat_completions")
    answers = []

    def change():
        answers.append(lab.client.put(url(lab), json={"coding_workflow": "plan"}))

    lab.work(edit(), DONE, hooks={1: change})
    assert answers[0].status_code == 409
    changed = lab.client.put(url(lab), json={"coding_workflow": "plan"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["coding_workflow"] == "plan"


def test_an_attempt_and_its_continuations_keep_their_workflow(lab):
    lab.work(edit(), DONE)
    choose(lab, "plan")
    with lab.factory() as db:
        task = db.get(Task, lab.task_id)
        first = db.query(TaskExecution).one()
        assert attempt_workflow(db, first) == ITERATIVE
        assert db.query(WorkflowBudget).one().policy_id == ITERATIVE_POLICY_ID
        # A resume or a recovery names its parent; a new start does not.
        assert new_attempt_workflow(db, task, first.id) == ITERATIVE
        assert new_attempt_workflow(db, task, None) == PLAN


def test_attempts_from_before_the_choice_are_known_by_their_budget(lab, monkeypatch):
    """Task 531 is continued as it was started, and its row stays as it is."""

    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 2)
    lab.work(edit(), call("run_tests", paths=[TEST]))
    choose(lab, None)
    with lab.factory() as db:
        attempt = db.query(TaskExecution).one()
        invocation = dict(attempt.dispatch_invocation)
        del invocation["coding_workflow"]
        # Only a record of an older version looks like this; it is immutable now.
        kept = db.execute(
            text(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                "AND tbl_name = 'task_executions'"
            )
        ).all()
        for name, _sql in kept:
            db.execute(text(f"DROP TRIGGER {name}"))
        attempt.dispatch_invocation = invocation
        attempt.dispatch_invocation_sha256 = dispatch_value_sha256(invocation)
        db.flush()
        for _name, sql in kept:
            db.execute(text(sql))
        db.commit()
        assert attempt_workflow(db, attempt) == ITERATIVE
        assert task_workflow(db, db.get(Task, lab.task_id)) == ITERATIVE
    # The change was complete: one request finishes it, for the usual review.
    _, second = send_back(lab, monkeypatch, DONE, note="Finish it as it is")
    assert second.status is TaskStatus.DONE, lab.outcome
    assert len(lab.model.requests) == 1
    assert behavior(second)["reviewer_request"] == "Finish it as it is"
    assert (lab.workspace / "shapes/area.py").read_text() == AREA
    assert accept(lab, second.id).status_code == 200
    assert (lab.workspace / "shapes/area.py").read_text() == FIXED


def test_a_session_starts_the_chosen_workflow_or_refuses(lab, monkeypatch):
    from fastapi import HTTPException

    from app.services.session.session_runtime_service import queue_task_for_session

    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "direct_ollama")
    with lab.factory() as db:
        session = db.get(SessionModel, lab.session_id)
        with pytest.raises(HTTPException) as refused:
            queue_task_for_session(db, session, lab.task_id, 60)
        assert refused.value.status_code == 409
        assert "/v1 address" in refused.value.detail


def test_migration_adds_an_empty_choice_and_can_repeat(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.sqlite3'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE tasks (id INTEGER PRIMARY KEY)"))
        connection.execute(text("INSERT INTO tasks (id) VALUES (531)"))
    with pytest.raises(RuntimeError):
        _verify_062_task_coding_workflow(engine)
    for _ in range(2):
        _migration_062_task_coding_workflow(engine)
    _verify_062_task_coding_workflow(engine)
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT id, coding_workflow FROM tasks")).all()
    assert rows == [(531, None)]


# --- Providers ----------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "http://127.0.0.1:8000/v1",  # vLLM
        "http://127.0.0.1:8081/v1",  # llama.cpp
        "http://127.0.0.1:11434/v1",  # Ollama
        "https://api.openai.com/v1",
    ],
)
def test_every_compatible_address_gets_the_conversation_and_its_tools(
    lab, monkeypatch, address
):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", address)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "k")
    lab.work(edit(), DONE)
    assert latest(lab).status is TaskStatus.DONE, lab.outcome
    first, second = lab.model.requests
    assert {tool["function"]["name"] for tool in first["tools"]} >= {"edit_file"}
    assert [m["role"] for m in second["messages"]][-2:] == ["assistant", "tool"]
    if "openai.com" in address:  # it refuses fields it does not know
        assert not {"temperature", "chat_template_kwargs", "max_tokens"} & set(first)


@pytest.mark.parametrize(("context", "limit"), [(32_768, 65_536), (16_000, 36_000)])
def test_requests_fit_a_smaller_context(lab, monkeypatch, context, limit):
    big = "".join(f"LINE_{n} = 'value number {n}'\n" for n in range(1200))
    commit(lab, **{"shapes/big.py": big})
    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", context)
    reads = [
        call("read_file", path="shapes/big.py", start_line=n * 100 + 1)
        for n in range(10)
    ]
    lab.work(*reads, edit(), DONE)
    assert latest(lab).status is TaskStatus.DONE, lab.outcome
    largest = max(len(json.dumps(request)) for request in lab.model.requests)
    assert limit // 2 < largest <= limit
